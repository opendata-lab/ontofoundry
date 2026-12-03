"""Persist import previews and apply confirmed imports directly to a session draft."""

from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select, update

from ontofoundry_api.adapters import get_adapter
from ontofoundry_api.adapters.base import ImportContext
from ontofoundry_api.adapters.native.importer import resolve_material_evidence
from ontofoundry_api.config import get_settings
from ontofoundry_api.contracts.imports import ImportPreview
from ontofoundry_api.db_models import (
    ChangeEventRecord,
    ImportRecord,
    MaterialRecord,
    ModelingSessionRecord,
    OntologyElementIdentityRecord,
    OntologyVersionRecord,
    WorkspaceRecord,
)
from ontofoundry_api.domain.accept_checks import Change, definition_issue_entries
from ontofoundry_api.domain.core import CoreDraft
from ontofoundry_api.domain.models import COLLECTIONS
from ontofoundry_api.domain.snapshot import draft_sha256, empty_snapshot, read_snapshot_json
from ontofoundry_api.services import draft_writes
from ontofoundry_api.services.errors import ConflictError, NotFoundError, ServiceError
from ontofoundry_api.services.import_integrity import payload_sha256
from ontofoundry_api.services.import_matching import build_candidate_graph
from ontofoundry_api.services.import_materials import store_import_materials
from ontofoundry_api.services.material_source import (
    MaterialSourceMissing,
    material_source_path,
)
from ontofoundry_api.services.materials_lookup import material_lookup

NATIVE_ADAPTERS = frozenset({"ontofoundry-core-1", "ontofoundry-core-1-package"})


def adapter_for(adapter_id):
    try:
        return get_adapter(adapter_id)
    except ValueError as error:
        raise NotFoundError(str(error), code="IMPORT_ADAPTER_NOT_FOUND") from error


def baseline(db, workspace):
    version = (
        db.get(OntologyVersionRecord, workspace.current_version_id)
        if workspace.current_version_id
        else None
    )
    return (
        read_snapshot_json(version.snapshot_json, workspace.id)
        if version
        else empty_snapshot(workspace.id)
    )


def identities(db, workspace_id):
    return {
        r.element_id: r.kind
        for r in db.scalars(
            select(OntologyElementIdentityRecord).where(
                OntologyElementIdentityRecord.workspace_id == workspace_id
            )
        )
    }


def preview_payload(record):
    return {
        key: getattr(record, key)
        for key in (
            "adapter",
            "filename",
            "raw_sha256",
            "formatted_sha256",
            "material_id",
            "report_json",
            "converted_json",
            "preview_json",
            "base_version_id",
            "base_version_sha256",
        )
    }


def get_import(db, workspace_id, adapter_id, import_id, *, lock=False):
    adapter = adapter_for(adapter_id)
    query = select(ImportRecord).where(
        ImportRecord.id == import_id,
        ImportRecord.workspace_id == workspace_id,
        ImportRecord.adapter == adapter.id,
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    record = db.scalar(query)
    if record is None:
        raise NotFoundError("导入报告不存在", code="IMPORT_NOT_FOUND")
    return record


def preview_import(db, settings, workspace_id, actor_id, adapter_id, filename, raw):
    adapter = adapter_for(adapter_id)
    workspace = db.get(WorkspaceRecord, workspace_id)
    if workspace is None:
        raise NotFoundError("工作空间不存在")
    base = baseline(db, workspace)
    from ontofoundry_api.db_models import ConnectionRecord, MetadataSnapshotRecord
    from ontofoundry_api.services.metadata_sync import normalize_schema

    connections = tuple(
        {
            "id": c.id,
            "name": c.name,
            "kind": c.kind,
            "default_schema": normalize_schema(c, None) or None,
        }
        for c in db.scalars(
            select(ConnectionRecord).where(ConnectionRecord.workspace_id == workspace_id)
        )
    )
    ids = [c["id"] for c in connections]
    registered = tuple(
        {"connection_id": snap.connection_id, "schema_name": snap.schema_name, **table}
        for snap in db.scalars(
            select(MetadataSnapshotRecord).where(MetadataSnapshotRecord.connection_id.in_(ids))
        )
        for table in snap.snapshot_json.get("tables", [])
        if not table.get("missing")
    )
    result = adapter.import_document(raw, ImportContext(UUID(workspace_id), connections, registered))
    if result.bundled_materials:
        from ontofoundry_api.services.material_store import store_text_material

        for entry in result.bundled_materials:
            store_text_material(
                db, settings, workspace_id, entry["name"], entry["data"].decode("utf-8")
            )
        db.flush()
    if result.pending_material_evidence:
        lookup = material_lookup(db, settings, workspace_id)

        def same_sha(sha):
            material = db.scalar(
                select(MaterialRecord).where(
                    MaterialRecord.workspace_id == workspace_id,
                    MaterialRecord.sha256 == sha,
                )
            )
            found = lookup(material.id) if material else None
            return (UUID(material.id), found[1]) if found else None

        result = resolve_material_evidence(result, same_sha)
    artifact, material = store_import_materials(db, settings, workspace_id, filename, raw)
    candidate = build_candidate_graph(
        CoreDraft.model_validate(base),
        result.model,
        native=adapter.id in NATIVE_ADAPTERS,
        registered=identities(db, workspace_id),
    )
    record = ImportRecord(
        id=str(uuid4()),
        workspace_id=workspace_id,
        created_by=actor_id,
        adapter=adapter.id,
        filename=Path(filename.replace("\\", "/")).name[:240] or "导入.json",
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        raw_artifact=artifact,
        material_id=material.id if material else None,
        formatted_sha256=material.sha256 if material else None,
        report_json=result.report.model_dump(mode="json"),
        converted_json=result.model.model_dump(mode="json"),
        preview_json={
            "id_map": candidate.id_map,
            "changes": candidate.changes,
            "unchanged": candidate.unchanged,
            "blocked": candidate.blocked,
        },
        base_version_id=workspace.current_version_id,
        base_version_sha256=draft_sha256(base),
        content_sha256="",
        completions_json=[],
    )
    record.content_sha256 = payload_sha256(preview_payload(record))
    db.add(record)
    db.commit()
    return import_view(db, record, settings=settings)


def import_change_ops(changes: list[dict], *, filename: str) -> list[dict]:
    """Translate candidate-graph changes into typed ops for ``draft_writes.apply_changes``."""
    return [
        {
            "operation": "patch" if change["operation"] == "update" else "create",
            "target_kind": change["target_kind"],
            "target_id": change["target_id"],
            "fields": {
                key: value for key, value in change["after"].items() if key != "id"
            },
            "reason": f"从文件导入：{filename}",
        }
        for change in changes
    ]


def element_sources(db, record, settings=None) -> dict[str, dict]:
    """Derive ``target_id -> source material locator & quote`` from the conversion report."""
    if not record.material_id or not record.formatted_sha256:
        return {}
    material = db.get(MaterialRecord, record.material_id)
    if material is None or material.sha256 != record.formatted_sha256:
        return {}
    resolved_settings = settings if settings is not None else get_settings()
    try:
        lines = material_source_path(db, resolved_settings, material).read_text().splitlines()
    except MaterialSourceMissing:
        return {}
    id_map = record.preview_json.get("id_map", {})
    blocked = {b["target_id"] for b in record.preview_json.get("blocked", [])}
    result: dict[str, dict] = {}
    for issue in record.report_json.get("issues", []):
        locator = issue.get("source_locator") or {}
        if locator.get("formatted_sha256") != record.formatted_sha256:
            continue
        start, end = locator.get("line_start"), locator.get("line_end")
        if not start or not end or start < 1 or end < start or end > len(lines):
            continue
        quote = "\n".join(lines[start - 1 : end])[:2000]
        for original_id in issue.get("target_element_ids", []):
            target = id_map.get(original_id, original_id)
            if target in blocked or target in result:
                continue
            result[target] = {
                "material_id": record.material_id,
                "material_sha256": record.formatted_sha256,
                "filename": record.filename,
                "source_path": issue.get("source_path", ""),
                "locator": {"line_start": start, "line_end": end},
                "quote": quote,
            }
    return result


def _import_written_events(db, record) -> list[ChangeEventRecord]:
    if not record.session_id:
        return []
    return list(
        db.scalars(
            select(ChangeEventRecord).where(
                ChangeEventRecord.workspace_id == record.workspace_id,
                ChangeEventRecord.session_id == record.session_id,
                ChangeEventRecord.subject == "draft",
                ChangeEventRecord.actor_kind == "import",
                ChangeEventRecord.cause_id.is_(None),
            )
        )
    )


def _replay_import_issues(db, record, written_events: list[ChangeEventRecord]) -> list[dict]:
    """Compute live completeness issues scoped strictly to targets written by this import."""
    if not record.session_id or not written_events:
        return []
    session = db.get(ModelingSessionRecord, record.session_id)
    if session is None:
        return []
    base_version = (
        db.get(OntologyVersionRecord, session.base_version_id)
        if session.base_version_id
        else None
    )
    base_defs = (
        read_snapshot_json(base_version.snapshot_json, record.workspace_id)
        if base_version
        else empty_snapshot(record.workspace_id)
    )
    after_defs = deepcopy(session.draft_json)
    written_dataset_ids = {
        ev.target_id
        for ev in written_events
        if ev.target_kind == "dataset" and ev.target_id
    }
    dataset_issues: list[dict] = []
    if written_dataset_ids:
        # Mark datasets not written by this import as unchanged so later manual
        # datasets neither leak issues nor fail validation for this import view.
        scoped_before = deepcopy(base_defs)
        base_datasets = {d["id"]: d for d in scoped_before.get("datasets", [])}
        for ds in after_defs.get("datasets", []):
            if ds["id"] not in written_dataset_ids:
                base_datasets[ds["id"]] = deepcopy(ds)
        scoped_before["datasets"] = list(base_datasets.values())
        try:
            dataset_issues = [
                issue
                for issue in draft_writes._check_datasets_for_write(
                    db, record.workspace_id, scoped_before, after_defs
                )
                if issue.get("target_id") in written_dataset_ids
            ]
        except ServiceError:
            dataset_issues = []
    base_by_id = {
        e["id"]: e for c in COLLECTIONS.values() for e in base_defs.get(c, [])
    }
    after_by_id = {
        e["id"]: e for c in COLLECTIONS.values() for e in after_defs.get(c, [])
    }
    def_changes = [
        Change(
            ev.target_kind,
            ev.target_id,
            after_by_id.get(ev.target_id),
            base_by_id.get(ev.target_id),
        )
        for ev in written_events
        if ev.target_kind and ev.target_id and ev.target_id in after_by_id
    ]
    def_issues = (
        definition_issue_entries(CoreDraft.model_validate(after_defs), def_changes)
        if def_changes
        else []
    )
    return [*dataset_issues, *def_issues]


def confirmed_view(db, record, *, write_result=None):
    if write_result is not None:
        written_count = len(write_result["written"])
        issues = write_result["issues"]
    else:
        written_events = _import_written_events(db, record)
        written_count = len(written_events)
        issues = _replay_import_issues(db, record, written_events)
    return {
        "session_id": record.session_id,
        "report_id": record.id,
        "written_count": written_count,
        "issues": issues,
    }


def import_view(db, record, *, settings=None):
    if record.preview_json.get("invalidated"):
        raise ServiceError(
            "导入转换结果已失效，请重新导入", code="IMPORT_INVALIDATED", status_code=409
        )
    changes = record.preview_json["changes"]
    return ImportPreview.model_validate(
        {
            "import_id": record.id,
            "adapter": record.adapter,
            "filename": record.filename,
            "report": record.report_json,
            "content_sha256": record.content_sha256,
            "raw_sha256": record.raw_sha256,
            "formatted_sha256": record.formatted_sha256,
            "material_id": record.material_id,
            "base_version_id": record.base_version_id,
            "proposal_summary": {
                "create": sum(c["operation"] == "create" for c in changes),
                "update": sum(c["operation"] == "update" for c in changes),
                "unchanged": record.preview_json["unchanged"],
                "blocked": record.preview_json["blocked"],
            },
            "id_map": record.preview_json["id_map"],
            "element_sources": element_sources(db, record, settings=settings),
            "document_error": any(
                i["outcome"] == "error" and i["construct"] == "document"
                for i in record.report_json["issues"]
            ),
            "confirmed": confirmed_view(db, record) if record.session_id else None,
        }
    )


def check_artifacts(record, settings, *, db):
    if record.content_sha256 != payload_sha256(preview_payload(record)):
        raise ConflictError("预览内容校验失败，请重新上传", code="IMPORT_CONTENT_CHANGED")
    path = settings.data_dir.resolve() / record.raw_artifact
    # A missing upload is not a changed upload: everything needed to confirm is
    # stored in the database, and deployments can lose the data directory. A
    # present file must still match the preview.
    if (
        path.is_file()
        and hashlib.sha256(path.read_bytes()).hexdigest() != record.raw_sha256
    ):
        raise ConflictError("原始文件已失效，请重新上传", code="IMPORT_ARTIFACT_CHANGED")
    if record.formatted_sha256:
        material = (
            db.get(MaterialRecord, record.material_id) if record.material_id else None
        )
        if material is None or material.sha256 != record.formatted_sha256:
            raise ConflictError(
                "引用材料已失效，请重新上传", code="IMPORT_ARTIFACT_CHANGED"
            )
        try:
            path = material_source_path(db, settings, material)
        except MaterialSourceMissing:
            raise ConflictError(
                "引用材料已失效，请重新上传", code="IMPORT_ARTIFACT_CHANGED"
            ) from None
        if hashlib.sha256(path.read_bytes()).hexdigest() != record.formatted_sha256:
            raise ConflictError(
                "引用材料已失效，请重新上传", code="IMPORT_ARTIFACT_CHANGED"
            )


def confirm_import(db, settings, workspace_id, actor_id, adapter_id, import_id, body):
    workspace = db.scalar(
        select(WorkspaceRecord)
        .where(WorkspaceRecord.id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    record = get_import(db, workspace_id, adapter_id, import_id, lock=True)
    if record.preview_json.get("invalidated"):
        raise ServiceError(
            "导入转换结果已失效，请重新导入", code="IMPORT_INVALIDATED", status_code=409
        )
    if (
        body.content_sha256 != record.content_sha256
        or (
            str(body.expected_current_version_id)
            if body.expected_current_version_id
            else None
        )
        != record.base_version_id
    ):
        raise ConflictError(
            "确认内容与预览不符，请重新预览", code="IMPORT_PREVIEW_MISMATCH"
        )
    request_hash = payload_sha256(body.model_dump(mode="json"))
    if record.session_id:
        if record.confirmation_sha256 != request_hash:
            raise ConflictError(
                "此预览已确认，请打开已生成会话",
                code="IMPORT_ALREADY_CONFIRMED",
                details=confirmed_view(db, record),
            )
        return confirmed_view(db, record)
    check_artifacts(record, settings, db=db)
    if (
        workspace.current_version_id != record.base_version_id
        or draft_sha256(baseline(db, workspace)) != record.base_version_sha256
    ):
        raise ConflictError(
            "已发布版本已变化，请重新预览文件",
            code="IMPORT_BASE_CHANGED",
            details={"current_version_id": workspace.current_version_id},
        )
    if any(
        i["outcome"] == "error" and i["construct"] == "document"
        for i in record.report_json["issues"]
    ):
        raise ServiceError(
            "文件校验失败，请修正后重新上传",
            code="IMPORT_DOCUMENT_INVALID",
            status_code=422,
        )
    # Compare-and-lock the head in the database, including on SQLite.
    guard = (
        WorkspaceRecord.current_version_id == record.base_version_id
        if record.base_version_id
        else WorkspaceRecord.current_version_id.is_(None)
    )
    pinned = db.execute(
        update(WorkspaceRecord)
        .where(WorkspaceRecord.id == workspace_id, guard)
        .values(
            current_version_id=WorkspaceRecord.current_version_id,
            updated_at=WorkspaceRecord.updated_at,
        )
    )
    if pinned.rowcount != 1:
        raise ConflictError("已发布版本已变化，请重新预览文件", code="IMPORT_BASE_CHANGED")
    # Conditional reservation also serializes SQLite confirmations.
    claimed = db.execute(
        update(ImportRecord)
        .where(ImportRecord.id == record.id, ImportRecord.confirmation_sha256.is_(None))
        .values(confirmation_sha256=request_hash)
    )
    if claimed.rowcount != 1:
        db.refresh(record)
        if record.session_id and record.confirmation_sha256 == request_hash:
            return confirmed_view(db, record)
        raise ConflictError("导入正在确认，请重试同一请求", code="IMPORT_CONFIRMING")
    base = baseline(db, workspace)
    # Recheck registry changes even when the published head is unchanged.
    recomputed = build_candidate_graph(
        CoreDraft.model_validate(base),
        CoreDraft.model_validate(record.converted_json),
        native=record.adapter in NATIVE_ADAPTERS,
        registered=identities(db, workspace_id),
    )
    if (
        recomputed.changes != record.preview_json["changes"]
        or recomputed.blocked != record.preview_json["blocked"]
    ):
        db.rollback()
        raise ConflictError("元素身份已变化，请重新预览", code="IMPORT_IDENTITIES_CHANGED")
    try:
        session = ModelingSessionRecord(
            id=str(uuid4()),
            workspace_id=workspace_id,
            created_by=actor_id,
            title=("导入 · " + record.filename)[:120],
            base_version_id=record.base_version_id,
            base_version_sha256=record.base_version_sha256,
            draft_json=base,
            draft_sha256=record.base_version_sha256,
            material_ids=[record.material_id] if record.material_id else [],
        )
        db.add(session)
        db.flush()
        ops = import_change_ops(record.preview_json["changes"], filename=record.filename)
        write_result = draft_writes.apply_changes(
            db,
            session,
            ops,
            actor_id,
            settings=settings,
            actor_kind="import",
            preserve_manual_evidence=record.adapter in NATIVE_ADAPTERS,
            commit=False,
        )
        record.session_id = session.id
        record.batch_id = None
        record.confirmation_sha256 = request_hash
        db.commit()
    except Exception:
        db.rollback()
        raise
    return confirmed_view(db, record, write_result=write_result)


# Temporary compatibility shim for legacy services/session_material_imports.py
# until Track D (agent_conversation) and Phase 3 cleanup remove it.
def store_import_batch(
    db, settings, session, base, changes, *, batch_id, evidence, manifest, actor_id
):
    from ontofoundry_api.contracts.proposals import (
        ParsedBatch,
        ParsedItem,
        group_items,
        item_fingerprint,
    )
    from ontofoundry_api.domain.canonical import element_sha256
    from ontofoundry_api.domain.evidence import check_material_evidence
    from ontofoundry_api.domain.models import ElementKind
    from ontofoundry_api.services.changes import check_proposal
    from ontofoundry_api.services.element_diff import field_changes
    from ontofoundry_api.services.proposals import store_batch

    lookup = material_lookup(db, settings, session.workspace_id)
    base_dump = CoreDraft.model_validate(base).model_dump(mode="json")
    items = []
    try:
        for index, change in enumerate(changes):
            collection = COLLECTIONS[ElementKind(change["target_kind"])]
            after, before = change["after"], change["before"]
            for entry in after.get("evidence", []):
                if entry["kind"] == "material":
                    check_material_evidence(entry, lookup, "导入证据")
            target_evidence = (evidence or {}).get(change["target_id"], [])
            for entry in target_evidence:
                check_material_evidence(entry, lookup, "文件来源")
            items.append(
                ParsedItem(
                    id=str(uuid5(UUID(batch_id), change["target_id"])),
                    ordinal=index,
                    client_ref=None,
                    operation=change["operation"],
                    target_kind=change["target_kind"],
                    target_id=change["target_id"],
                    expected_target_hash=element_sha256(before, collection=collection)
                    if before
                    else None,
                    before=before,
                    after=after,
                    field_changes=field_changes(before, after) if before else [],
                    evidence=target_evidence,
                    reason="从文件导入，等待成员审阅",
                    fingerprint=item_fingerprint(
                        change["operation"], change["target_kind"], change["target_id"], after
                    ),
                )
            )
        group_items(base_dump, items, references_resolved=True)
    except ValueError as error:
        raise ServiceError(
            "导入提案校验失败：" + str(error),
            code="IMPORT_PROPOSAL_INVALID",
            status_code=422,
        ) from error
    parsed = ParsedBatch(
        batch_id, payload_sha256([batch_id, *[i.fingerprint for i in items]]), items
    )
    parsed.items = check_proposal(db, session.workspace_id, session, parsed.items, settings).items
    return store_batch(
        db,
        workspace_id=session.workspace_id,
        session_id=session.id,
        task_id=None,
        manifest=manifest,
        parsed=parsed,
        actor_id=actor_id,
        actor_kind="import",
    )
