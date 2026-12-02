"""Session-scoped human writes exercise the direct draft write pipeline (MM-01..MM-05)."""

import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from jsonschema import Draft202012Validator
from test_element_save import save_body, submit
from test_modeling import ONTOLOGY, ROOT, create_session, publish, published_snapshot

from ontofoundry_api.contracts.session_writes import session_writes_schema
from ontofoundry_api.db_models import (
    ChangeEventRecord,
    ElementSaveRequestRecord,
    ModelingSessionRecord,
    ProposalBatchRecord,
    UserRecord,
)
from ontofoundry_api.services.workspaces import DEV_USER_ID


def edited(session, description):
    draft = deepcopy(session["draft"])
    draft["object_types"][0]["description"] = description
    return draft


def draft_events(client, session):
    response = client.get(ROOT + f"/sessions/{session['id']}/unpublished-changes")
    assert response.status_code == 200, response.text
    return response.json()["items"]


def test_save_writes_directly_to_draft_and_never_publishes(client):
    session = create_session(client)
    before = client.get(ONTOLOGY + "/version").json()
    draft = edited(session, "人工修改")
    response = submit(client, draft, session=session)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["revision"] == session["revision"] + 1
    assert saved["unpublished_change_count"] == 1
    assert saved["base_version_id"] == session["base_version_id"]
    assert saved["pending_proposal_count"] == 0
    assert saved["write_issues"] == []
    assert client.get(ONTOLOGY + "/version").json() == before

    [event] = draft_events(client, saved)
    assert event["actor_id"] == DEV_USER_ID
    assert event["actor_kind"] == "human"
    assert event["action"] == "updated"
    assert event["target_id"] == draft["object_types"][0]["id"]
    assert event["before"] == session["draft"]["object_types"][0]
    assert event["after"] == saved["draft"]["object_types"][0]
    assert event["undo_event_id"] is not None
    assert event["undoable_event_ids"] == [event["undo_event_id"]]
    with client.app.state.session_factory() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(ProposalBatchRecord)) == 0
        assert db.scalar(sa.select(sa.func.count()).select_from(ElementSaveRequestRecord)) == 0


def test_repeated_save_records_each_change_and_return_to_original_clears_diff(client):
    initial = create_session(client)
    first = submit(client, edited(initial, "第一次"), session=initial).json()
    second = submit(client, edited(first, "第二次"), session=first).json()
    items = draft_events(client, second)
    assert len(items) == 1
    assert items[0]["before"] == initial["draft"]["object_types"][0]
    assert items[0]["after"]["description"] == "第二次"
    assert len(items[0]["undoable_event_ids"]) == 2
    assert second["unpublished_change_count"] == 1
    reverted = submit(client, initial["draft"], session=second).json()
    assert reverted["unpublished_change_count"] == 0
    assert reverted["draft"] == initial["draft"]
    assert draft_events(client, reverted) == []


def test_unbound_property_succeeds_with_write_issues_and_blocks_publish(client):
    from pr23_fixtures import example_session

    session = example_session(client, "01-basic-sales", published=True)
    draft = deepcopy(session["draft"])
    owner = draft["object_types"][0]["id"]
    prop = {"id": str(uuid4()), "owner_type_id": owner, "name": "fiction_grade", "value_kind": "string"}
    draft["properties"].append(prop)
    body = save_body(client, session, draft, target_id=owner)
    endpoint = ROOT + f"/sessions/{session['id']}/element-saves"
    response = client.post(endpoint, json=body)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert any("未绑定" in issue["message"] for issue in saved["write_issues"])

    issues = client.get(ROOT + f"/sessions/{session['id']}/publish-issues").json()
    assert issues["publishable"] is False
    assert any("未绑定" in issue["message"] for issue in issues["issues"])

    # Fixing the binding clears write_issues and makes the draft publishable.
    fixed_draft = deepcopy(saved["draft"])
    mapping = next(m for m in fixed_draft["mappings"] if m["type_id"] == owner)
    mapping["fields"][prop["name"]] = {"kind": "column", "source_id": "main", "column": "region"}
    fixed_body = save_body(client, saved, fixed_draft, target_id=owner)
    corrected = client.post(endpoint, json=fixed_body)
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["write_issues"] == []
    assert client.get(ROOT + f"/sessions/{session['id']}/publish-issues").json()["publishable"] is True


def test_invalid_condition_is_rejected_without_records(client):
    from pr23_fixtures import example_session

    session = example_session(client, "01-basic-sales", published=True)
    draft = deepcopy(session["draft"])
    rule = draft["rules"][0]
    rule["expression"] = "1 + 2"
    owner_id = rule["owner_id"]
    if rule["owner_kind"] == "property":
        owner_id = next(p for p in draft["properties"] if p["id"] == owner_id)["owner_type_id"]
    owner = next(o for o in draft["object_types"] if o["id"] == owner_id)
    response = submit(client, draft, session=session, target_id=owner["id"])
    assert response.status_code == 422, response.text
    assert "条件" in response.text
    assert draft_events(client, session) == []


def test_other_session_publication_is_not_imported_by_save(client):
    old, other = create_session(client), create_session(client)
    current = submit(client, edited(other, "另一会话发布"), session=other).json()
    assert publish(client, current).status_code == 200
    draft = deepcopy(old["draft"])
    draft["object_types"][0]["display_name"] = "旧会话标题"
    saved = submit(client, draft, session=old)
    assert saved.status_code == 200, saved.text
    result = saved.json()
    [event] = draft_events(client, result)
    assert event["before"] == old["draft"]["object_types"][0]
    assert event["after"]["description"] == event["before"]["description"]
    assert result["base_version_id"] == old["base_version_id"]
    assert published_snapshot(client)["object_types"][0]["description"] == "另一会话发布"


def test_publish_then_save_starts_fresh_unpublished_list(client):
    initial = create_session(client)
    first = submit(client, edited(initial, "待发布"), session=initial).json()
    [old_ev] = draft_events(client, first)
    published = publish(client, first)
    assert published.status_code == 200, published.text
    current = published.json()["session"]
    assert current["unpublished_change_count"] == 0
    assert draft_events(client, current) == []
    second = submit(client, edited(current, "新的修改"), session=current).json()
    [new_ev] = draft_events(client, second)
    assert new_ev["undo_event_id"] != old_ev["undo_event_id"]
    assert new_ev["before"] == current["draft"]["object_types"][0]


def test_patch_settings_rejects_draft_and_put_is_removed(client):
    session = create_session(client)
    endpoint = ROOT + f"/sessions/{session['id']}"
    body = {"revision": session["revision"], "draft": session["draft"]}
    assert client.put(endpoint, json=body).status_code == 405
    assert client.patch(endpoint, json=body).status_code == 422
    response = client.patch(endpoint, json={"revision": session["revision"], "title": "仅改设置", "mode": "chat"})
    assert response.status_code == 200, response.text
    assert response.json()["draft"] == session["draft"]
    assert response.json()["title"] == "仅改设置" and response.json()["mode"] == "chat"
    assert client.post(ROOT + "/element-saves", json={}).status_code == 404
    assert client.post(ROOT + "/element-saves/preview", json={}).status_code == 404


def test_personal_session_unique_visible_and_concurrent_creation(client):
    with ThreadPoolExecutor(max_workers=3) as workers:
        responses = list(workers.map(lambda _: client.get(ROOT + "/sessions/personal"), range(3)))
    assert all(response.status_code == 200 for response in responses), [r.text for r in responses]
    assert len({r.json()["id"] for r in responses}) == 1
    session = responses[0].json()
    assert session["unpublished_change_count"] == 0
    assert session["id"] in {s["id"] for s in client.get(ROOT + "/sessions").json()["items"]}
    assert submit(client, edited(session, "会话外编辑"), session=session).status_code == 200


def test_personal_session_unique_per_workspace_and_user(client):
    from types import SimpleNamespace

    from ontofoundry_api.services.sessions import personal_session

    wid = client.post("/api/v1/workspaces", json={"name": "虚构协作空间", "slug": "fiction-personal"}).json()["id"]
    first = client.get(ROOT + "/sessions/personal").json()
    other_space = client.get(f"/api/v1/workspaces/{wid}/sessions/personal").json()
    assert first["id"] != other_space["id"]
    with client.app.state.session_factory() as db:
        user_id = str(uuid4())
        db.add(UserRecord(id=user_id, username="fiction-personal", display_name="虚构协作者"))
        db.commit()
        other_user = personal_session(first["workspace_id"], db, SimpleNamespace(id=user_id))
        assert other_user["id"] != first["id"]
        assert other_user["workspace_id"] == first["workspace_id"]


def test_session_contract_artifact_matches_actual_responses(client):
    schema = session_writes_schema()
    path = Path(__file__).parents[1] / "src/ontofoundry_api/contracts/ontofoundry.session-writes.v1.schema.json"
    assert json.loads(path.read_text()) == schema
    Draft202012Validator.check_schema(schema)
    session = client.get(ROOT + "/sessions/personal").json()
    validator = Draft202012Validator({"$ref": "#/$defs/SessionRead", "$defs": schema["$defs"]})
    validator.validate(session)
    saved = submit(client, edited(session, "契约校验"), session=session)
    assert saved.status_code == 200, saved.text
    validator.validate(saved.json())


def test_migration_preserves_existing_sessions_and_enforces_personal_uniqueness():
    path = Path(__file__).parents[1] / "src/ontofoundry_api/alembic/versions/20261116_000001_human_saves.py"
    spec = importlib.util.spec_from_file_location("human_saves", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == "20261113_000001"
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    sa.Table("users", metadata, sa.Column("id", sa.String(36), primary_key=True))
    sa.Table(
        "modeling_sessions",
        metadata,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), nullable=False),
        sa.UniqueConstraint("workspace_id", "id", name="uq_modeling_sessions_ws_id"),
    )
    metadata.create_all(engine)
    with engine.begin() as db:
        db.execute(sa.text("INSERT INTO users (id) VALUES ('fiction-user')"))
        db.execute(sa.text("INSERT INTO modeling_sessions (id, workspace_id) VALUES ('old', 'fiction-space')"))
        migration.op = Operations(MigrationContext.configure(db))
        migration.upgrade()
        assert db.execute(sa.text("SELECT personal_owner_id, human_batch_id FROM modeling_sessions WHERE id = 'old'")).one() == (None, None)
        db.execute(sa.text("INSERT INTO modeling_sessions (id, workspace_id, personal_owner_id) VALUES ('personal', 'fiction-space', 'fiction-user')"))
        with db.begin_nested(), pytest.raises(sa.exc.IntegrityError):
            db.execute(sa.text("INSERT INTO modeling_sessions (id, workspace_id, personal_owner_id) VALUES ('duplicate', 'fiction-space', 'fiction-user')"))
        assert "element_save_requests" in sa.inspect(db).get_table_names()
        migration.downgrade()
        assert "element_save_requests" not in sa.inspect(db).get_table_names()
        assert {c["name"] for c in sa.inspect(db).get_columns("modeling_sessions")} == {"id", "workspace_id"}
    engine.dispose()


def test_manual_evidence_author_is_stamped_and_immutable(client):
    session = create_session(client)
    candidate = edited(session, "人工证据")
    candidate["object_types"][0]["evidence"].append(
        {
            "kind": "manual",
            "id": str(uuid4()),
            "note": "虚构业务说明",
            "created_by": "fiction-forged-user",
            "created_at": "2000-01-01T00:00:00Z",
        }
    )
    response = submit(client, candidate, session=session)
    assert response.status_code == 200, response.text
    saved = response.json()
    evidence = saved["draft"]["object_types"][0]["evidence"][-1]
    assert evidence["created_by"] == DEV_USER_ID and not evidence["created_at"].startswith("2000-")
    revised = deepcopy(saved["draft"])
    revised["object_types"][0]["evidence"][-1]["note"] = "修改原证据"
    rejected = submit(client, revised, session=saved)
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "MANUAL_EVIDENCE_IMMUTABLE"


def test_human_save_undo_restores_first_before_image_with_cascade(client):
    initial = create_session(client)
    first = submit(client, edited(initial, "第一次修改"), session=initial).json()
    second = submit(client, edited(first, "第二次修改"), session=first).json()
    [diff_item] = draft_events(client, second)
    assert len(diff_item["undoable_event_ids"]) == 2
    response = client.post(
        ROOT + f"/sessions/{second['id']}/unpublished-changes/{diff_item['undo_event_id']}/undo",
        json={"expected_session_revision": second["revision"]},
    )
    assert response.status_code == 200, response.text
    restored = response.json()["session"]
    assert restored["draft"] == initial["draft"]
    assert restored["unpublished_change_count"] == 0
    assert len(response.json()["undone_event_ids"]) == 2
    assert draft_events(client, restored) == []


def test_failure_during_draft_write_rolls_everything_back(client, monkeypatch):
    from ontofoundry_api.services import change_log
    from ontofoundry_api.services.errors import ServiceError

    session = create_session(client)
    original_record = change_log.record_draft_event

    def interrupted(*args, **kwargs):
        original_record(*args, **kwargs)
        raise ServiceError("虚构事务中断", code="FICTION_INTERRUPTED", status_code=422)

    monkeypatch.setattr(change_log, "record_draft_event", interrupted)
    rejected = submit(client, edited(session, "应回滚的修改"), session=session)
    assert rejected.status_code == 422 and rejected.json()["error"]["code"] == "FICTION_INTERRUPTED"
    with client.app.state.session_factory() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(ChangeEventRecord)) == 0
        item = db.get(ModelingSessionRecord, session["id"])
        assert item.revision == session["revision"]
        assert item.draft_json == session["draft"]


def test_concurrent_saves_have_one_revision_winner(client):
    session = create_session(client)
    candidates = [edited(session, value) for value in ("并发甲", "并发乙")]
    bodies = [save_body(client, session, draft, target_id=draft["object_types"][0]["id"]) for draft in candidates]
    endpoint = ROOT + f"/sessions/{session['id']}/element-saves"
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda body: client.post(endpoint, json=body), bodies))
    assert sorted(r.status_code for r in results) == [200, 409], [r.text for r in results]
    assert len(draft_events(client, session)) == 1


@pytest.mark.parametrize("legacy_owner", [False, True])
def test_abandoned_personal_session_is_replaced_and_rejects_new_saves(client, legacy_owner):
    initial = client.get(ROOT + "/sessions/personal").json()
    candidate = edited(initial, "放弃前保存")
    body = save_body(client, initial, candidate, target_id=candidate["object_types"][0]["id"])
    endpoint = ROOT + f"/sessions/{initial['id']}/element-saves"
    saved = client.post(endpoint, json=body)
    assert saved.status_code == 200, saved.text
    assert client.post(ROOT + f"/sessions/{initial['id']}/abandon").status_code == 200
    if legacy_owner:
        with client.app.state.session_factory() as db:
            db.get(ModelingSessionRecord, initial["id"]).personal_owner_id = DEV_USER_ID
            db.commit()
    with ThreadPoolExecutor(max_workers=3) as workers:
        responses = list(workers.map(lambda _: client.get(ROOT + "/sessions/personal"), range(3)))
    assert all(response.status_code == 200 for response in responses), [r.text for r in responses]
    assert len({r.json()["id"] for r in responses}) == 1
    replacement = responses[0].json()
    assert replacement["id"] != initial["id"] and replacement["abandoned_at"] is None
    assert submit(client, edited(replacement, "新个人会话修改"), session=replacement).status_code == 200
    abandoned = client.get(ROOT + f"/sessions/{initial['id']}").json()
    rejected = submit(client, edited(abandoned, "放弃后的新修改"), session=abandoned)
    assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "SESSION_ABANDONED"
    with client.app.state.session_factory() as db:
        assert db.get(ModelingSessionRecord, initial["id"]).personal_owner_id is None
        assert db.get(ModelingSessionRecord, initial["id"]).abandoned_at is not None


def test_multi_element_save_records_shared_atomic_group_and_undoes_together(client):
    initial = create_session(client)
    candidate = edited(initial, "整组修改")
    candidate["properties"][0]["description"] = "属性修改"
    response = submit(client, candidate, session=initial)
    assert response.status_code == 200, response.text
    first = response.json()
    events = draft_events(client, first)
    assert len(events) == 2
    assert events[0]["atomic_group_id"] is not None
    assert events[0]["atomic_group_id"] == events[1]["atomic_group_id"]

    undone = client.post(
        ROOT + f"/sessions/{first['id']}/unpublished-changes/{events[0]['undo_event_id']}/undo",
        json={"expected_session_revision": first["revision"]},
    )
    assert undone.status_code == 200, undone.text
    assert len(undone.json()["undone_event_ids"]) == 2
    assert undone.json()["session"]["draft"] == initial["draft"]


def test_noop_save_keeps_revision_and_writes_no_events(client):
    initial = create_session(client)
    stored = client.get(ROOT + f"/sessions/{initial['id']}").json()
    body = save_body(client, initial, initial["draft"], target_id=initial["draft"]["object_types"][0]["id"])
    endpoint = ROOT + f"/sessions/{initial['id']}/element-saves"
    response = client.post(endpoint, json=body)
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["revision"] == initial["revision"] and first["draft"] == initial["draft"]
    assert first["updated_at"] == stored["updated_at"]
    assert draft_events(client, initial) == []
    # The editor opened before the no-op can still save using its original revision.
    saved = submit(client, edited(initial, "之后的修改"), session=initial)
    assert saved.status_code == 200, saved.text
