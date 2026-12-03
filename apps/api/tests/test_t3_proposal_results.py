"""T3: a proposals-contract run stores a batch and never touches the draft."""

from __future__ import annotations

from run_helpers import RUN_TOKEN, TASK_ID, row, submit
from sqlalchemy import select, update
from test_modeling import create_session
from test_t1_proposal_contract import items_only

from ontofoundry_api.db_models import (
    ModelingSessionRecord,
    ProposalBatchRecord,
    ProposalItemDependencyRecord,
    ProposalItemRecord,
)
from ontofoundry_api.domain.canonical import element_sha256, snapshot_sha256


def proposals_run(client) -> tuple[dict, dict]:
    """A session whose finished run was pinned to its current draft."""
    session = create_session(client)
    draft = session["draft"]
    manifest = {
        "run_token": RUN_TOKEN,
        "workspace_id": session["workspace_id"],
        "session_id": session["id"],
        "base_version_id": session["base_version_id"],
        "base_version_sha256": session["base_version_sha256"],
        "source_session_revision": session["revision"] + 1,
        "source_draft_sha256": snapshot_sha256(draft),
        "materials": [],
        "producer": {"agent_id": "agent", "skill": "ontofoundry-modeling", "mode": "model"},
        "result_contract": "proposals",
        "pinned_draft": draft,
        "input_files": {"schema": "inputs/schema.json", "materials": []},
    }
    with client.app.state.session_factory() as db:
        db.execute(
            update(ModelingSessionRecord)
            .where(ModelingSessionRecord.id == session["id"])
            .values(
                task_status="finished",
                dataagent_topic_id="topic-1",
                dataagent_task_id=TASK_ID,
                dataagent_task_mode="model",
                dataagent_run_token=RUN_TOKEN,
                result_state="",
                revision=session["revision"] + 1,
                run_manifest_json=manifest,
            )
        )
        db.commit()
    session["revision"] += 1
    return session, manifest


def result(manifest: dict, items: list[dict]) -> dict:
    return {"items": items_only(items)}


def some_items(draft: dict) -> list[dict]:
    target = draft["object_types"][0]
    return [
        {
            "client_ref": "po",
            "operation": "create",
            "target_kind": "object_type",
            "target_id": None,
            "expected_target_hash": None,
            "before": None,
            "after": {"display_name": "采购订单", "name": "purchase_order"},
        },
        {
            "client_ref": "po-no",
            "operation": "create",
            "target_kind": "property",
            "target_id": None,
            "expected_target_hash": None,
            "before": None,
            "after": {
                "owner_type_id": {"client_ref": "po"},
                "value_kind": "string",
                "display_name": "订单号",
                "name": "order_no",
            },
        },
        {
            "operation": "update",
            "target_kind": "object_type",
            "target_id": target["id"],
            "expected_target_hash": element_sha256(target, collection="object_types"),
            "before": target,
            "after": {
                **{k: v for k, v in target.items() if k != "id"},
                "description": "提案修改",
            },
        },
    ]


def stored(client, session_id):
    with client.app.state.session_factory() as db:
        batches = db.scalars(
            select(ProposalBatchRecord).where(ProposalBatchRecord.session_id == session_id)
        ).all()
        items = db.scalars(
            select(ProposalItemRecord)
            .where(ProposalItemRecord.session_id == session_id)
            .order_by(ProposalItemRecord.ordinal)
        ).all()
        deps = db.scalars(
            select(ProposalItemDependencyRecord).where(
                ProposalItemDependencyRecord.session_id == session_id
            )
        ).all()
        for value in [*batches, *items, *deps]:
            db.expunge(value)
    return batches, items, deps


def test_result_is_stored_as_a_batch_and_the_draft_is_untouched(client):
    session, manifest = proposals_run(client)
    before = row(client, session["id"])
    report = submit(client, session["id"], result(manifest, some_items(session["draft"])))
    assert report.passed

    after = row(client, session["id"])
    assert after.draft_json == before.draft_json
    assert after.revision == before.revision
    assert "3 条提案" in after.task_detail
    batches, items, deps = stored(client, session["id"])
    assert [b.status for b in batches] == ["available"]
    assert [i.operation for i in items] == ["create", "create", "update"]
    assert {i.status for i in items} == {"pending"}
    assert [(d.item_id, d.depends_on_item_id) for d in deps] == [(items[1].id, items[0].id)]


def test_consuming_the_same_result_twice_changes_nothing(client):
    session, manifest = proposals_run(client)
    payload = result(manifest, some_items(session["draft"]))
    assert submit(client, session["id"], payload).passed
    assert submit(client, session["id"], payload).passed
    batches, items, _ = stored(client, session["id"])
    assert len(batches) == 1 and len(items) == 3


def test_a_rejected_result_creates_no_batch(client):
    session, manifest = proposals_run(client)
    bad = result(manifest, some_items(session["draft"]))
    bad["items"][2]["expected_target_hash"] = "0" * 64
    assert not submit(client, session["id"], bad).passed
    batches, items, _ = stored(client, session["id"])
    assert batches == [] and items == []
    assert row(client, session["id"]).draft_json == session["draft"]


def test_unexpected_parse_failure_uses_standard_rejection(client, monkeypatch):
    from ontofoundry_api.services import proposal_submit

    session, manifest = proposals_run(client)

    def broken(*args, **kwargs):
        raise KeyError("client_ref")

    monkeypatch.setattr(proposal_submit, "parse_agent", broken)
    report = submit(client, session["id"], result(manifest, []))
    assert not report.passed and "校验异常" in report.errors[0].message
    assert row(client, session["id"]).draft_json == session["draft"]
    batches, items, _ = stored(client, session["id"])
    assert items == []
    assert batches == []


