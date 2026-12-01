"""Persist and reuse stepwise artifacts without invoking external services."""

import json
from copy import deepcopy

import pytest
from run_helpers import RUN_TOKEN, reconcile, row
from test_materials import upload as upload_material
from test_modeling import ROOT, create_session
from test_t3_proposal_results import proposals_run

from ontofoundry_api.api import agent_conversation
from ontofoundry_api.db_models import ModelingSessionRecord
from ontofoundry_api.domain.snapshot import empty_snapshot
from ontofoundry_api.services.dataagent import DataAgentClient, DataAgentError
from ontofoundry_api.services.modeling_input import scenario_facts


def set_row(client, session_id, **values):
    with client.app.state.session_factory() as db:
        record = db.get(ModelingSessionRecord, session_id)
        for key, value in values.items():
            setattr(record, key, value)
        db.commit()


def downloads(monkeypatch, files):
    paths = []

    async def download(self, topic_id, path):
        assert topic_id == "topic-1"
        paths.append(path)
        value = files.get(path, DataAgentError("missing", status_code=404))
        if isinstance(value, BaseException):
            raise value
        return (
            value
            if isinstance(value, bytes)
            else json.dumps(value, ensure_ascii=False).encode()
        ), "application/json"

    monkeypatch.setattr(DataAgentClient, "download", download)
    return paths


def test_finished_run_without_result_fails_and_ignores_old_marker(client, monkeypatch):
    # Questions and plan approval now happen inside the run; a leftover
    # needs-input file from an older skill is not a reason to wait.
    session, _ = proposals_run(client)
    paths = downloads(
        monkeypatch,
        {f"output/ontofoundry-needs-input-{RUN_TOKEN}.json": {"run_token": RUN_TOKEN, "questions": ["请确认范围"]}},
    )
    assert reconcile(client, session["id"]) == "failed_permanent"
    assert not any("needs-input" in path for path in paths)
    assert "没有产出提案" in row(client, session["id"]).task_detail


@pytest.fixture
def fake_agent(client, monkeypatch):
    uploads, prompts, delivered = {}, [], []

    class FakeAgent:
        async def create_topic(self, *_):
            return {"topic_id": "topic-1"}

        async def upload(self, topic_id, name, content, media_type):
            assert topic_id == "topic-1"
            path = "inputs/" + name
            uploads[path] = content
            return {"rel_path": path}

        async def deliver(self, **kwargs):
            prompts.append(kwargs["content"])
            delivered.append(kwargs)
            return {"task_id": f"fictional-task-{len(prompts)}", "task_status": "running"}

    monkeypatch.setattr(agent_conversation, "_client", lambda *_: FakeAgent())
    monkeypatch.setattr(agent_conversation, "_require_configured", lambda *_: None)
    client.app.state.settings.modeling_result_contract = "proposals"
    fake_agent_deliveries.clear()
    fake_agent_deliveries.extend([delivered])
    return uploads, prompts

fake_agent_deliveries: list[list[dict]] = []


def send(client, session_id, mode="model", settings=None):
    response = client.post(
        ROOT + f"/sessions/{session_id}/agent-conversation/messages",
        json={"content": "确认虚构订单范围", "metadata": {"mode": mode}, **({"settings": settings} if settings else {})},
    )
    assert response.status_code == 202, response.text
    return row(client, session_id).run_manifest_json


def work_pack(uploads, manifest):
    return json.loads(uploads[manifest["input_files"]["work_pack"]])


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"permission_mode": "plan"}, "plan"),
        ({"permission_mode": "default"}, "default"),
        ({"permission_mode": "acceptEdits"}, "acceptEdits"),
        ({"permission_mode": "bypassPermissions"}, "bypassPermissions"),
        (None, "default"),
    ],
)
def test_permission_mode_reaches_dataagent(client, fake_agent, settings, expected):
    session, _ = proposals_run(client)
    set_row(client, session["id"], task_status="finished", result_state="done")
    uploads, prompts = fake_agent
    manifest = send(client, session["id"], settings=settings)
    assert fake_agent_deliveries[0][-1]["permission_mode"] == expected
    pack = work_pack(uploads, manifest)
    access = json.loads(uploads[pack["platform_check_file"]])
    base = (client.app.state.settings.public_base_url or str(client.base_url)).rstrip("/")
    workspace_url = f"{base}/api/v1/workspaces/{session['workspace_id']}"
    assert access["url"] == workspace_url + "/mcp"
    assert access["submit_url"] == workspace_url + f"/sessions/{session['id']}/proposals"
    assert access["no_change_url"] == workspace_url + f"/sessions/{session['id']}/no-change"
    assert "needs_input_file" not in pack and "prior_plan_file" not in pack
    assert "待确认" not in prompts[-1]
    assert "工作流：modeling/" in prompts[-1]


def test_chat_never_plans(client, fake_agent):
    session, _ = proposals_run(client)
    set_row(client, session["id"], task_status="finished", result_state="done", mode="chat")
    send(client, session["id"], "chat", settings={"permission_mode": "plan"})
    assert fake_agent_deliveries[0][-1]["permission_mode"] is None


def test_unknown_permission_mode_is_rejected(client, fake_agent):
    session, _ = proposals_run(client)
    set_row(client, session["id"], task_status="finished", result_state="done")
    response = client.post(
        ROOT + f"/sessions/{session['id']}/agent-conversation/messages",
        json={"content": "确认虚构订单范围", "settings": {"permission_mode": "dontAsk"}},
    )
    assert response.status_code == 422


def test_scenario_facts_first_then_added_material_and_table_are_in_pack(
    client, fake_agent
):
    from test_linked_tables import link, register

    session = create_session(client)
    set_row(client, session["id"], draft_json=empty_snapshot(session["workspace_id"]), table_scope="selected")
    uploads, _ = fake_agent
    first = send(client, session["id"])
    assert first["input_files"]["scenario_facts"] == {"draft_empty": True}
    assert work_pack(uploads, first)["scenario_facts"] == {"draft_empty": True}
    material = upload_material(client, "虚构新增范围.md")
    connection = register(client, ["fiction_orders"])
    set_row(
        client,
        session["id"],
        task_status="finished",
        result_state="done",
        material_ids=[material["id"]],
        linked_tables=[link(connection, "fiction_orders")],
    )
    second = send(client, session["id"])
    receipt_ids = [m["id"] for m in second["materials"] if m["id"] != material["id"]]
    assert receipt_ids == []
    expected = {
        "draft_empty": True,
        "new_material_ids": [material["id"], *receipt_ids],
        "new_table_count": 1,
    }
    assert second["input_files"]["scenario_facts"] == expected
    assert work_pack(uploads, second)["scenario_facts"] == expected
    set_row(client, session["id"], task_status="finished", result_state="done")
    third = send(client, session["id"])
    assert work_pack(uploads, third)["scenario_facts"] == {
        "draft_empty": True,
        "new_material_ids": [],
        "new_table_count": 0,
    }


def test_scenario_facts_compare_full_table_identity_and_do_not_guess_scenario():
    draft = {"object_types": [{"id": "fictional-object"}]}
    previous = {
        "materials": [{"id": "old"}],
        "input_files": {
            "tables": [{"connection": "云帆资料库", "table": "fictional.orders"}]
        },
    }
    tables = [
        {"key": "t3", "connection": "云帆资料库", "table": "fictional.orders"},
        {"key": "t4", "connection": "雾岭资料库", "table": "fictional.orders"},
    ]
    before = deepcopy((draft, previous, tables))
    assert scenario_facts(
        draft, {"materials": [{"id": "old"}, {"id": "new"}]}, previous, tables
    ) == {"draft_empty": False, "new_material_ids": ["new"], "new_table_count": 1}
    assert (draft, previous, tables) == before
    assert scenario_facts(draft, {}, {}, tables) == {"draft_empty": False}


def test_permanent_failure_records_only_workflow_excerpts_and_sizes(client, monkeypatch):
    # A rejected result never reaches this point since SC-05: the agent saw
    # the rejection when it submitted, so the run simply has no batch.
    session, manifest = proposals_run(client)
    manifest["repair_used"] = 2
    set_row(client, session["id"], run_manifest_json=manifest)
    plan = ("场景：全量\n" + "虚构范围" * 2000).encode()
    notes = ("虚构证据" * 2000).encode()
    parts = {
        f"modeling/parts/{name}.json": b"large-private-body" * 2000
        for name in ("01-types", "02-links", "03-datasets", "04-metrics-rules", "05-facts")
    }
    files = {"modeling/plan.md": plan, "modeling/notes.md": notes, **parts}
    paths = downloads(monkeypatch, files)

    async def forbidden(*args, **kwargs):
        pytest.fail("An exhausted run cannot invoke a repair agent")

    monkeypatch.setattr(DataAgentClient, "deliver", forbidden)
    assert reconcile(client, session["id"]) == "failed_permanent"
    current = row(client, session["id"])
    diagnostics = current.run_manifest_json["workflow_diagnostics"]
    assert [entry["path"] for entry in diagnostics] == list(files)[:7]
    for entry in diagnostics:
        original = files[entry["path"]]
        assert entry["bytes"] == len(original)
        assert entry == (
            {
                "path": entry["path"],
                "bytes": len(original),
                "excerpt": original[:4096].decode("utf-8", "ignore"),
            }
            if entry["path"].endswith(".md")
            else {"path": entry["path"], "bytes": len(original)}
        )
        assert entry["path"] in current.task_detail
    assert "large-private-body" not in json.dumps(current.run_manifest_json)
    assert paths[-7:] == list(files)[:7]
    assert current.task_status == "finished"
    assert current.result_state == "failed_permanent"
    assert "没有产出提案" in current.task_detail
    assert current.draft_json == session["draft"]


def test_no_change_turn_settles_done_and_preserves_pending_proposals(client):
    from ontofoundry_api.services.run_credentials import RunGrant, issue

    session, _ = proposals_run(client)
    set_row(client, session["id"], task_status="running")
    token = issue(
        client.app.state.settings.session_secret,
        RunGrant(
            workspace_id=session["workspace_id"],
            session_id=session["id"],
            run_token=RUN_TOKEN,
            version_id=session["base_version_id"],
            user_id=session["created_by"],
        ),
    )
    headers = {"Authorization": f"Bearer {token}"}
    first = client.post(
        ROOT + f"/sessions/{session['id']}/no-change",
        json={"reason": "仅回答用户关于字段口径的疑问"},
        headers=headers,
    )
    assert first.status_code == 200, first.text
    assert first.json()["passed"] is True
    assert "仅作答复" in first.json()["detail"]

    # Idempotent retry succeeds; submitting proposals afterwards is rejected.
    retry = client.post(
        ROOT + f"/sessions/{session['id']}/no-change",
        json={"reason": "重复调用"},
        headers=headers,
    )
    assert retry.status_code == 200 and retry.json()["passed"] is True
    late_submit = client.post(
        ROOT + f"/sessions/{session['id']}/proposals",
        json={"items": []},
        headers=headers,
    )
    assert late_submit.status_code == 200 and late_submit.json()["passed"] is False
    assert late_submit.json()["errors"][0]["code"] == "RUN_ALREADY_SUBMITTED"

    # Reconciling after finish stays done instead of failing with failed_permanent.
    set_row(client, session["id"], task_status="finished", last_result_task_id=None, result_state="pending")
    assert reconcile(client, session["id"]) == "done"
    current = row(client, session["id"])
    assert current.result_state == "done"
    assert "仅作答复" in current.task_detail


def test_no_change_turn_keeps_existing_pending_batch_reviewable_and_survives_refresh(client, fake_agent):
    from test_t4_proposal_decisions import create, decide, seed_batch

    from ontofoundry_api.services.modeling_runs import _persist_task_projection
    from ontofoundry_api.services.run_credentials import RunGrant, issue

    session = create_session(client)
    batch = seed_batch(
        client,
        session,
        [
            create("a", "object_type", {"name": "fiction_item_a", "display_name": "虚构甲"}),
            create("b", "object_type", {"name": "fiction_item_b", "display_name": "虚构乙"}),
            create("c", "object_type", {"name": "fiction_item_c", "display_name": "虚构丙"}),
        ],
    )
    # Start a Q&A modeling turn while 3 proposals are pending.
    manifest = send(client, session["id"])
    run_token = manifest["run_token"]
    current = row(client, session["id"])
    token = issue(
        client.app.state.settings.session_secret,
        RunGrant(
            workspace_id=session["workspace_id"],
            session_id=session["id"],
            run_token=run_token,
            version_id=session["base_version_id"],
            user_id=session["created_by"],
        ),
    )
    headers = {"Authorization": f"Bearer {token}"}
    res = client.post(
        ROOT + f"/sessions/{session['id']}/no-change",
        json={"reason": "解释待审提案"},
        headers=headers,
    )
    assert res.status_code == 200 and res.json()["passed"] is True

    # Normal status projection to finished must preserve the no-change task_detail.
    assert (
        _persist_task_projection(
            client.app.state.session_factory,
            session["id"],
            task_id=current.dataagent_task_id,
            upstream_status="finished",
            detail="DataAgent 处理完成",
        )
        == "finished"
    )
    after_finish = row(client, session["id"])
    assert after_finish.result_state == "done"
    assert after_finish.task_detail == "本轮仅作答复，未修改提案"

    # Existing pending batch must remain writable (read_only=False) for both accept and reject.
    detail = client.get(ROOT + f"/sessions/{session['id']}/proposal-batches/{batch['id']}").json()
    assert detail["read_only"] is False
    latest_session = client.get(ROOT + f"/sessions/{session['id']}").json()
    accepted = decide(client, latest_session, [(batch["items"][0]["id"], "accept")])
    assert accepted.status_code == 200, accepted.text
    latest_session = client.get(ROOT + f"/sessions/{session['id']}").json()
    rejected = decide(client, latest_session, [(batch["items"][1]["id"], "reject")])
    assert rejected.status_code == 200, rejected.text

    # A second consecutive Q&A turn that gets cancelled AFTER /no-change stays settled consistently.
    manifest2 = send(client, session["id"])
    current2 = row(client, session["id"])
    token2 = issue(
        client.app.state.settings.session_secret,
        RunGrant(
            workspace_id=session["workspace_id"],
            session_id=session["id"],
            run_token=manifest2["run_token"],
            version_id=session["base_version_id"],
            user_id=session["created_by"],
        ),
    )
    headers2 = {"Authorization": f"Bearer {token2}"}
    assert client.post(ROOT + f"/sessions/{session['id']}/no-change", json={"reason": "再次答疑"}, headers=headers2).json()["passed"] is True
    _persist_task_projection(
        client.app.state.session_factory,
        session["id"],
        task_id=current2.dataagent_task_id,
        upstream_status="cancelled",
        detail="已取消",
    )
    after_cancel = row(client, session["id"])
    assert after_cancel.result_state == "done"
    assert after_cancel.task_detail == "本轮仅作答复，未修改提案"
    assert client.post(ROOT + f"/sessions/{session['id']}/no-change", json={}, headers=headers2).json()["passed"] is True
    # Batch is still reviewable after the second Q&A turn too.
    assert client.get(ROOT + f"/sessions/{session['id']}/proposal-batches/{batch['id']}").json()["read_only"] is False


def test_fast_no_change_callback_before_task_registration_is_preserved(client, monkeypatch):
    from ontofoundry_api.services.proposal_submit import record_no_change

    session = create_session(client)
    uploads = {}

    class FastCallbackAgent:
        async def create_topic(self, *_):
            return {"topic_id": "topic-fast"}

        async def upload(self, topic_id, name, content, media_type):
            path = "inputs/" + name
            uploads[path] = content
            return {"rel_path": path}

        async def deliver(self, **kwargs):
            # Simulate /no-change committing on another DB session while task_status is still "submitting".
            current = row(client, session["id"])
            with client.app.state.session_factory() as callback_db:
                resp = record_no_change(
                    callback_db,
                    session["workspace_id"],
                    session["id"],
                    current.dataagent_run_token,
                    reason="快速答疑回执",
                )
            assert resp.passed is True
            return {"task_id": "fictional-fast-task", "task_status": "running"}

    monkeypatch.setattr(agent_conversation, "_client", lambda *_: FastCallbackAgent())
    monkeypatch.setattr(agent_conversation, "_require_configured", lambda *_: None)
    manifest = send(client, session["id"])
    assert manifest["no_changes"] is True
    assert manifest["no_changes_reason"] == "快速答疑回执"
    current = row(client, session["id"])
    assert current.result_state == "done"
    assert current.task_detail == "本轮仅作答复，未修改提案"
    assert current.last_result_task_id == "fictional-fast-task"
    set_row(client, session["id"], task_status="finished", last_result_task_id=None, result_state="pending")
    assert reconcile(client, session["id"], task_id="fictional-fast-task") == "done"


def test_no_change_committed_between_registration_read_and_write_is_not_lost(client, monkeypatch):
    """Even on SQLite (where FOR UPDATE is a no-op), a /no-change committing AFTER
    registration reads the manifest and BEFORE registration writes must not be lost."""
    from ontofoundry_api.services.proposal_submit import record_no_change

    session = create_session(client)
    uploads = {}

    class SlowRegisterAgent:
        async def create_topic(self, *_):
            return {"topic_id": "topic-race"}

        async def upload(self, topic_id, name, content, media_type):
            path = "inputs/" + name
            uploads[path] = content
            return {"rel_path": path}

        async def deliver(self, **kwargs):
            return {"task_id": "fictional-race-task", "task_status": "running"}

    real_extract = agent_conversation._submission_state_from
    injected = {"done": False}

    def interleave_callback(manifest):
        result = real_extract(manifest)
        if not injected["done"]:
            injected["done"] = True
            current = row(client, session["id"])
            with client.app.state.session_factory() as callback_db:
                resp = record_no_change(
                    callback_db,
                    session["workspace_id"],
                    session["id"],
                    current.dataagent_run_token,
                    reason="登记读写之间并发到达",
                )
            assert resp.passed is True
        return result

    monkeypatch.setattr(agent_conversation, "_client", lambda *_: SlowRegisterAgent())
    monkeypatch.setattr(agent_conversation, "_require_configured", lambda *_: None)
    monkeypatch.setattr(agent_conversation, "_submission_state_from", interleave_callback)

    manifest = send(client, session["id"])
    assert injected["done"] is True
    assert manifest["no_changes"] is True
    assert manifest["no_changes_reason"] == "登记读写之间并发到达"
    current = row(client, session["id"])
    assert current.result_state == "done"
    assert current.task_detail == "本轮仅作答复，未修改提案"
    assert current.last_result_task_id == "fictional-race-task"
    set_row(client, session["id"], task_status="finished", last_result_task_id=None, result_state="pending")
    assert reconcile(client, session["id"], task_id="fictional-race-task") == "done"


def test_stale_submission_recovery_does_not_overwrite_concurrent_no_change(client):
    """If /no-change commits while stale-submission recovery is querying DataAgent,
    _fail_stale_submission must keep result_state='done' and manifest['no_changes']."""
    from test_t4_proposal_decisions import create, seed_batch

    from ontofoundry_api.services.modeling_runs import _fail_stale_submission
    from ontofoundry_api.services.proposal_submit import record_no_change

    session = create_session(client)
    batch = seed_batch(
        client,
        session,
        [create("x", "object_type", {"name": "fiction_stale_x", "display_name": "虚构超时对象"})],
    )
    set_row(
        client,
        session["id"],
        task_status="submitting",
        dataagent_task_id=None,
        dataagent_run_token="stale-run-token",
        result_state="pending",
        run_manifest_json={"run_token": "stale-run-token", "source_session_revision": session["revision"] + 1},
    )
    # Snapshot taken BEFORE the remote DataAgent query (as recovery does).
    stale_item = row(client, session["id"])
    # /no-change commits during the remote query.
    with client.app.state.session_factory() as callback_db:
        resp = record_no_change(
            callback_db,
            session["workspace_id"],
            session["id"],
            "stale-run-token",
            reason="超时查询期间已答疑",
        )
    assert resp.passed is True
    # Remote query returns empty and calls _fail_stale_submission with the stale snapshot.
    assert (
        _fail_stale_submission(
            client.app.state.session_factory,
            stale_item,
            detail="未找到上次提交对应的 DataAgent 任务，请重试",
        )
        is True
    )
    after = row(client, session["id"])
    assert after.task_status == "failed"
    assert after.result_state == "done"
    assert after.task_detail == "本轮仅作答复，未修改提案"
    assert after.run_manifest_json.get("no_changes") is True
    assert "invalidated" not in after.run_manifest_json
    assert client.get(ROOT + f"/sessions/{session['id']}/proposal-batches/{batch['id']}").json()["read_only"] is False
