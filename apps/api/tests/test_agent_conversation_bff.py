from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, select, update

from ontofoundry_api.api.agent_conversation import (
    material_attachment_rel_path,
    present_messages,
)
from ontofoundry_api.db_models import (
    MaterialRecord,
    ModelingSessionRecord,
    ProposalBatchRecord,
    SessionMaterialImportRecord,
    WorkspaceMemberRecord,
)
from ontofoundry_api.services.dataagent import ACTIVE_TASK_STATUSES
from ontofoundry_api.services.demo import DEMO_WORKSPACE_ID
from ontofoundry_api.services.run_status import to_run_status

ROOT = f"/api/v1/workspaces/{DEMO_WORKSPACE_ID}"
OTHER_WORKSPACE_ID = "00000000-0000-0000-0000-000000000099"


def _create_session(
    client, title: str = "Agent Conversation 契约", mode: str = "model"
) -> dict:
    response = client.post(ROOT + "/sessions", json={"title": title, "mode": mode})
    assert response.status_code == 201, response.text
    return response.json()


def _endpoint(session_id: str) -> str:
    return ROOT + f"/sessions/{session_id}/agent-conversation"


def _install_transport(monkeypatch, handler) -> None:
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(real_async_client, transport=transport),
    )


def _configure(client) -> None:
    settings = client.app.state.settings
    settings.dataagent_base_url = "https://dataagent.example"


def _json_request(request: httpx.Request) -> dict:
    return json.loads(request.read())


def _messages_response(items: list[dict], *, page: int = 1, total: int | None = None):
    return httpx.Response(
        200,
        json={
            "topic_id": "topic-1",
            "page": page,
            "page_size": 500,
            "order": "asc",
            "total": len(items) if total is None else total,
            "items": items,
        },
    )


def _topic_response(
    topic_id: str = "topic-1",
    *,
    current_task_id: str | None = None,
    current_task_status: str | None = None,
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "topic_id": topic_id,
            "title": "虚构主题",
            "current_task_id": current_task_id,
            "current_task_status": current_task_status,
        },
    )


def _set_session(client, session_id: str, **values) -> None:
    with client.app.state.session_factory() as db:
        db.execute(
            update(ModelingSessionRecord)
            .where(ModelingSessionRecord.id == session_id)
            .values(**values)
        )
        db.commit()


def _session_row(client, session_id: str) -> ModelingSessionRecord:
    with client.app.state.session_factory() as db:
        item = db.get(ModelingSessionRecord, session_id)
        assert item is not None
        db.expunge(item)
        return item


def _upload_material(client, name: str = "虚构需求.md", content: bytes = b"# \xe8\x99\x9a\xe6\x9e\x84\n\xe5\x86\x85\xe5\xae\xb9\n") -> dict:
    response = client.post(ROOT + "/materials", params={"name": name}, content=content)
    assert response.status_code == 201, response.text
    return response.json()


def test_all_six_endpoints_enforce_private_workspace_permissions(client):
    session = _create_session(client)
    base = _endpoint(session["id"])
    calls = [
        ("GET", base, None),
        ("POST", base + "/messages", {"content": "hello", "metadata": {}}),
        ("GET", base + "/events", None),
        ("POST", base + "/cancel", {"task_id": "task-1"}),
        (
            "POST",
            base + "/interactions",
            {
                "task_id": "task-1",
                "kind": "question",
                "request_id": "q-1",
                "payload": {"answers": []},
            },
        ),
        ("GET", base + "/files/output/result.json", None),
    ]

    with client.app.state.session_factory() as db:
        db.execute(
            delete(WorkspaceMemberRecord).where(
                WorkspaceMemberRecord.workspace_id == str(DEMO_WORKSPACE_ID)
            )
        )
        db.commit()

    from ontofoundry_api.api.auth import Principal, current_principal

    client.app.dependency_overrides[current_principal] = lambda: Principal(
        str(uuid4()), "fiction-visitor", "虚构访客", None
    )
    for method, path, payload in calls:
        response = client.request(method, path, json=payload)
        assert response.status_code == (404 if method == "GET" else 403), (
            method,
            path,
            response.text,
        )

    for method, path, payload in calls:
        other_path = path.replace(str(DEMO_WORKSPACE_ID), OTHER_WORKSPACE_ID)
        response = client.request(method, other_path, json=payload)
        assert response.status_code == (404 if method == "GET" else 403), (
            method,
            other_path,
            response.text,
        )


def test_topic_is_lazy_created_then_reused_without_file_uploads_or_run_credentials(
    client, monkeypatch
):
    _configure(client)
    session = _create_session(client, title="新的建模会话")
    base = _endpoint(session["id"])
    created = 0
    delivered: list[dict] = []
    messages: list[dict] = []
    topic_titles: list[str] = []
    current_task: dict[str, str | None] = {"id": None, "status": None}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal created
        path = request.url.path
        if request.method == "POST" and path.endswith("/files"):
            raise AssertionError("conversation BFF must never upload files to DataAgent")
        if request.method == "POST" and path.endswith("/topics"):
            created += 1
            topic_titles.append(_json_request(request)["title"])
            return httpx.Response(200, json={"topic_id": "topic-1"})
        if request.method == "GET" and path.endswith("/topics/topic-1"):
            return _topic_response(
                "topic-1",
                current_task_id=current_task["id"],
                current_task_status=current_task["status"],
            )
        if path.endswith("/tasks/deliver-message"):
            payload = _json_request(request)
            delivered.append(payload)
            task_id = f"task-{len(delivered)}"
            current_task["id"] = task_id
            current_task["status"] = "finished"
            messages.append(
                {
                    "message_id": f"message-{len(delivered)}",
                    "topic_id": "topic-1",
                    "task_id": task_id,
                    "sender_type": "user",
                    "type": "text",
                    "content": payload["content"],
                    "seq_id": len(delivered),
                }
            )
            return httpx.Response(200, json={"task_id": task_id, "task_status": "waiting"})
        if path.endswith("/topics/topic-1/messages"):
            return _messages_response(messages)
        if "/tasks/task-" in path:
            task_id = path.rsplit("/", 1)[-1]
            return httpx.Response(
                200, json={"task_id": task_id, "task_status": "finished"}
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _install_transport(monkeypatch, handler)

    empty = client.get(base)
    assert empty.status_code == 200
    assert empty.json() == {"messages": [], "run": None}
    assert created == 0

    first = client.post(
        base + "/messages",
        json={
            "content": "业务场景：星湾零售核心业务本体构建\n本次需求：第一轮长需求描述超过二十个字符",
            "metadata": {},
        },
    )
    assert first.status_code == 202, first.text
    assert first.json()["task_id"] == "task-1"
    assert first.json()["status"] == "queued"
    assert "metadata" not in first.json()
    assert created == 1
    assert topic_titles == ["星湾零售核心业务本体构建"]
    assert _session_row(client, session["id"]).title == "星湾零售核心业务本体构建"
    assert _session_row(client, session["id"]).dataagent_topic_id == "topic-1"
    # No run credential, no work pack, no automatic request material.
    assert "ofrun." not in delivered[0]["content"]
    assert f"session_id: {session['id']}" in delivered[0]["content"]
    assert delivered[0]["permission_mode"] == "plan"
    with client.app.state.session_factory() as db:
        assert db.scalar(select(MaterialRecord.id)) is None

    refreshed = client.get(base)
    assert refreshed.status_code == 200, refreshed.text
    assert len(refreshed.json()["messages"]) == 1
    assert refreshed.json()["messages"][0]["content"] == (
        "业务场景：星湾零售核心业务本体构建\n本次需求：第一轮长需求描述超过二十个字符"
    )
    assert refreshed.json()["run"]["task_id"] == "task-1"
    assert refreshed.json()["run"]["status"] == "finished"

    second = client.post(
        base + "/messages",
        json={"content": "第二轮", "metadata": {"mode": "chat"}},
    )
    assert second.status_code == 202, second.text
    assert second.json()["task_id"] == "task-2"
    assert created == 1
    assert len(delivered) == 2
    assert delivered[1]["permission_mode"] == "plan"


def test_dataagent_identity_headers_are_complete(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        if request.url.path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-1"})
        return httpx.Response(200, json={"task_id": "task-1", "task_status": "waiting"})

    _install_transport(monkeypatch, handler)
    response = client.post(
        _endpoint(session["id"]) + "/messages",
        json={"content": "hello", "metadata": {}},
    )
    assert response.status_code == 202, response.text
    assert seen
    for headers in seen:
        assert headers["X-DataAgent-Client"] == "widget"
        assert headers["X-DataAgent-Website-Id"] == "ontofoundry"
        assert headers["X-DataAgent-User-Id"] == "dev"
        assert "X-DataAgent-Access-Key" not in headers


def test_get_fetches_all_history_pages(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    _set_session(client, session["id"], dataagent_topic_id="topic-1")
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/topics/topic-1"):
            return _topic_response("topic-1")
        page = int(request.url.params["page"])
        pages.append(page)
        start = (page - 1) * 500
        size = 500 if page < 3 else 1
        items = [
            {
                "message_id": f"message-{index}",
                "topic_id": "topic-1",
                "sender_type": "user",
                "type": "text",
                "content": str(index),
                "seq_id": index,
            }
            for index in range(start, start + size)
        ]
        return _messages_response(items, page=page, total=1001)

    _install_transport(monkeypatch, handler)
    response = client.get(_endpoint(session["id"]))
    assert response.status_code == 200, response.text
    assert len(response.json()["messages"]) == 1001
    assert pages == [1, 2, 3]


def test_history_shows_the_users_words_and_never_a_run_credential(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    _set_session(client, session["id"], dataagent_topic_id="topic-1")
    credential = "ofrun..eJxtyjsOAjEMANG7.ar0SSA.JnYQncKX-zLKQeSs"
    prompt = (
        "[OntoFoundry 会话上下文]\nrun_token: abc\n"
        f"Authorization: Bearer {credential}\n\n[用户消息]\n补充采购员"
    )
    items = [
        {
            "message_id": "m1",
            "topic_id": "topic-1",
            "sender_type": "user",
            "type": "text",
            "content": prompt,
            "seq_id": 1,
        },
        {
            "message_id": "m2",
            "topic_id": "topic-1",
            "sender_type": "assistant",
            "type": "text",
            "content": "完成",
            "seq_id": 2,
            "blocks": [
                {"type": "tool", "input": {"command": f'TOKEN="{credential}" curl …'}}
            ],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/topics/topic-1"):
            return _topic_response("topic-1")
        return _messages_response(items, page=1, total=2)

    _install_transport(monkeypatch, handler)

    response = client.get(_endpoint(session["id"]))

    assert response.status_code == 200, response.text
    user, assistant = response.json()["messages"]
    assert user["content"] == "补充采购员"
    assert "ofrun..eJ" not in response.text
    assert assistant["blocks"][0]["input"]["command"] == 'TOKEN="ofrun.***" curl …'


def test_history_shows_only_user_words_after_legacy_modeling(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    _set_session(client, session["id"], dataagent_topic_id="topic-1")
    modeling_prompt = (
        "模式：建模\n工作包：uploads/ontofoundry-work-pack-6bbd4c3fce1d2b823ef40944b9e5400f.json\n"
        "run_token：6bbd4c3fce1d2b823ef40944b9e5400f\n"
        "结果：output/ontofoundry-result-6bbd4c3fce1d2b823ef40944b9e5400f.json\n"
        "工作流：modeling/\n先加载建模技能并按其入口运行初始化；不必先列目录，也不必读上下文或 Schema 全文。\n\n"
        "[用户消息]\n根据材料和关联的表建立星河零售的本体。"
    )
    items = [
        {
            "message_id": "m1",
            "topic_id": "topic-1",
            "sender_type": "user",
            "type": "text",
            "content": modeling_prompt,
            "seq_id": 1,
        },
        {
            "message_id": "m2",
            "topic_id": "topic-1",
            "sender_type": "assistant",
            "type": "text",
            "content": "已完成建模。",
            "seq_id": 2,
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/topics/topic-1"):
            return _topic_response("topic-1")
        return _messages_response(items, page=1, total=2)

    _install_transport(monkeypatch, handler)

    response = client.get(_endpoint(session["id"]))

    assert response.status_code == 200, response.text
    user, assistant = response.json()["messages"]
    assert user["content"] == "根据材料和关联的表建立星河零售的本体。"
    assert "attachments" not in user
    assert "模式：建模" not in user["content"]
    assert "工作包" not in user["content"]
    assert "run_token" not in user["content"]
    assert assistant["content"] == "已完成建模。"


def test_attachments_forwarded_restored_on_refresh_and_allow_attachment_only_turn(
    client, monkeypatch
):
    _configure(client)
    session = _create_session(client, title="新的建模会话")
    m1 = _upload_material(client, "星湾需求.md", b"# \xe6\x98\x9f\xe6\xb9\xbe\xe9\x9c\x80\xe6\xb1\x82\n")
    m2 = _upload_material(client, "词表（v2）.yaml", b"items:\n  - a\n")
    delivered: list[dict] = []
    messages: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-att"})
        if request.method == "GET" and path.endswith("/topics/topic-att"):
            return _topic_response(
                "topic-att", current_task_id="task-2", current_task_status="finished"
            )
        if path.endswith("/deliver-message"):
            payload = _json_request(request)
            delivered.append(payload)
            task_id = f"task-{len(delivered)}"
            messages.append(
                {
                    "message_id": f"msg-{len(delivered)}",
                    "topic_id": "topic-att",
                    "task_id": task_id,
                    "sender_type": "user",
                    "type": "text",
                    "content": payload["content"],
                    "seq_id": len(delivered),
                }
            )
            return httpx.Response(200, json={"task_id": task_id, "task_status": "waiting"})
        if path.endswith("/topics/topic-att/messages"):
            return _messages_response(messages)
        if "/tasks/task-" in path:
            return httpx.Response(200, json={"task_id": "task-2", "task_status": "finished"})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    _install_transport(monkeypatch, handler)
    base = _endpoint(session["id"])

    # Turn 1: attachment-only (no text), passed as material ID strings with a duplicate.
    first = client.post(
        base + "/messages",
        json={"content": "", "attachments": [m1["id"], m2["id"], m1["id"]]},
    )
    assert first.status_code == 202, first.text
    assert _session_row(client, session["id"]).title == "星湾需求建模"
    assert delivered[0]["content"] == (
        f"[OntoFoundry 会话]\nsession_id: {session['id']}\n"
        f"本条消息附带材料：\n"
        f"- 《星湾需求.md》（{m1['id']}）\n"
        f"- 《词表（v2）.yaml》（{m2['id']}）\n\n"
        "[用户消息]\n"
    )

    # Turn 2: text + SDK ConversationAttachment object shape.
    second = client.post(
        base + "/messages",
        json={
            "content": "请参考这份材料\n- 《不是附件》（fake-id）",
            "attachments": [
                {
                    "name": "client-ignored.md",
                    "relPath": material_attachment_rel_path(m1["id"], m1["name"]),
                    "mediaType": "text/markdown",
                    "size": 999999,
                }
            ],
        },
    )
    assert second.status_code == 202, second.text
    # Backend uses authoritative material name from the database.
    assert f"- 《星湾需求.md》（{m1['id']}）" in delivered[1]["content"]
    assert "client-ignored.md" not in delivered[1]["content"]

    # Refresh restores attachments from forwarded headers with real sizes and previewable relPath.
    refreshed = client.get(base)
    assert refreshed.status_code == 200, refreshed.text
    msg1, msg2 = refreshed.json()["messages"]
    assert msg1["content"] == ""
    assert msg1["attachments"] == [
        {
            "name": "星湾需求.md",
            "relPath": f"materials/{m1['id']}/星湾需求.md",
            "mediaType": "text/markdown",
            "size": m1["byte_size"],
        },
        {
            "name": "词表（v2）.yaml",
            "relPath": f"materials/{m2['id']}/词表（v2）.yaml",
            "mediaType": "application/yaml",
            "size": m2["byte_size"],
        },
    ]
    assert msg2["content"] == "请参考这份材料\n- 《不是附件》（fake-id）"
    assert msg2["attachments"] == [
        {
            "name": "星湾需求.md",
            "relPath": f"materials/{m1['id']}/星湾需求.md",
            "mediaType": "text/markdown",
            "size": m1["byte_size"],
        }
    ]


def test_attachment_validation_rejects_empty_missing_and_cross_workspace(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    other_material_id = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(
            MaterialRecord(
                id=other_material_id,
                workspace_id=OTHER_WORKSPACE_ID,
                name="他空间材料.md",
                sha256="b" * 64,
                byte_size=10,
            )
        )
        db.commit()

    base = _endpoint(session["id"])
    # Empty content and no attachments -> 422.
    assert client.post(base + "/messages", json={"content": ""}).status_code == 422
    assert client.post(base + "/messages", json={"content": "   "}).status_code == 422
    # Missing material -> 422.
    missing = client.post(base + "/messages", json={"attachments": [str(uuid4())]})
    assert missing.status_code == 422
    # Material from another workspace -> 422.
    foreign = client.post(base + "/messages", json={"attachments": [other_material_id]})
    assert foreign.status_code == 422


def test_sending_ossie_material_does_not_implicitly_import(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    ossie = json.dumps({"version": "1.0", "ontology": []}).encode()
    material = _upload_material(client, "虚构货运.ossie.json", ossie)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-1"})
        if request.url.path.endswith("/deliver-message"):
            return httpx.Response(200, json={"task_id": "task-1", "task_status": "waiting"})
        raise AssertionError(request.url.path)

    _install_transport(monkeypatch, handler)
    response = client.post(
        _endpoint(session["id"]) + "/messages",
        json={"content": "请分析这份文件", "attachments": [material["id"]]},
    )
    assert response.status_code == 202, response.text
    with client.app.state.session_factory() as db:
        assert db.scalar(select(SessionMaterialImportRecord.id)) is None
        assert db.scalar(select(ProposalBatchRecord.id)) is None


@pytest.mark.parametrize("active_status", sorted(ACTIVE_TASK_STATUSES))
def test_post_rejects_when_dataagent_topic_has_active_task(
    client, monkeypatch, active_status
):
    _configure(client)
    session = _create_session(client)
    _set_session(client, session["id"], dataagent_topic_id="topic-1", task_status="idle")
    delivered = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal delivered
        if request.method == "GET" and request.url.path.endswith("/topics/topic-1"):
            return _topic_response(
                "topic-1",
                current_task_id="task-busy",
                current_task_status=active_status,
            )
        if request.url.path.endswith("/deliver-message"):
            delivered += 1
            return httpx.Response(200, json={"task_id": "task-2", "task_status": "waiting"})
        raise AssertionError(request.url.path)

    _install_transport(monkeypatch, handler)
    response = client.post(
        _endpoint(session["id"]) + "/messages",
        json={"content": "第二条消息", "metadata": {}},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "SESSION_RUNNING"
    assert delivered == 0


def test_post_allows_send_when_topic_idle_even_if_legacy_db_status_was_running(
    client, monkeypatch
):
    """DataAgent topic status replaces session_gate's local DB occupation check."""
    _configure(client)
    session = _create_session(client)
    _set_session(
        client,
        session["id"],
        dataagent_topic_id="topic-1",
        task_status="running",
        result_state="processing",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/topics/topic-1"):
            return _topic_response(
                "topic-1", current_task_id="task-old", current_task_status="finished"
            )
        if request.url.path.endswith("/deliver-message"):
            return httpx.Response(200, json={"task_id": "task-new", "task_status": "waiting"})
        raise AssertionError(request.url.path)

    _install_transport(monkeypatch, handler)
    response = client.post(
        _endpoint(session["id"]) + "/messages",
        json={"content": "继续建模"},
    )
    assert response.status_code == 202, response.text
    assert response.json()["task_id"] == "task-new"


def test_concurrent_posts_deliver_only_once(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    deliver_count = 0
    topic_status: str | None = None
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal deliver_count, topic_status
        if request.method == "POST" and request.url.path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-1"})
        if request.method == "GET" and request.url.path.endswith("/topics/topic-1"):
            return _topic_response(
                "topic-1",
                current_task_id="task-1" if topic_status else None,
                current_task_status=topic_status,
            )
        if request.url.path.endswith("/deliver-message"):
            with lock:
                deliver_count += 1
                topic_status = "waiting"
            time.sleep(0.15)
            return httpx.Response(200, json={"task_id": "task-1", "task_status": "waiting"})
        raise AssertionError(request.url.path)

    _install_transport(monkeypatch, handler)
    url = _endpoint(session["id"]) + "/messages"

    def send():
        return client.post(url, json={"content": "race", "metadata": {}})

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda _: send(), range(2)))

    assert sorted(response.status_code for response in responses) == [202, 409]
    assert deliver_count == 1


@pytest.mark.asyncio
async def test_in_flight_concurrent_posts_reject_second_before_topic_created(
    client, monkeypatch
):
    """Two simultaneous sends on a new session reject the second in-flight before create_topic."""
    import asyncio

    from ontofoundry_api.api import agent_conversation

    _configure(client)
    session = _create_session(client)
    started = asyncio.Event()
    release = asyncio.Event()
    create_calls = 0

    class SlowAgent:
        async def create_topic(self, *_):
            nonlocal create_calls
            create_calls += 1
            started.set()
            await release.wait()
            return {"topic_id": "topic-race"}

        async def deliver(self, **_):
            return {"task_id": "task-race", "task_status": "waiting"}

    monkeypatch.setattr(agent_conversation, "_client", lambda *_: SlowAgent())
    transport = httpx.ASGITransport(app=client.app)
    url = _endpoint(session["id"]) + "/messages"
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        first_task = asyncio.create_task(ac.post(url, json={"content": "first"}))
        await started.wait()
        second = await ac.post(url, json={"content": "second"})
        release.set()
        first = await first_task

    assert first.status_code == 202, first.text
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "SESSION_RUNNING"
    assert create_calls == 1


@pytest.mark.parametrize("failure_kind", ["connection-refused", "bad-request"])
def test_definite_deliver_failure_deletes_newly_created_topic(
    client, monkeypatch, failure_kind
):
    _configure(client)
    session = _create_session(client)
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-new"})
        if request.method == "DELETE":
            deleted.append(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path.endswith("/deliver-message"):
            if failure_kind == "bad-request":
                return httpx.Response(422, json={"detail": "invalid prompt"})
            raise httpx.ConnectError("connection refused", request=request)
        raise AssertionError(request.url.path)

    _install_transport(monkeypatch, handler)
    response = client.post(
        _endpoint(session["id"]) + "/messages",
        json={"content": "hello", "metadata": {}},
    )
    assert response.status_code == (422 if failure_kind == "bad-request" else 503)
    assert _session_row(client, session["id"]).dataagent_topic_id is None
    assert deleted == ["topic-new"]


def test_unknown_deliver_failure_preserves_new_topic_for_refresh(client, monkeypatch):
    _configure(client)
    session = _create_session(client)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-new"})
        if path.endswith("/deliver-message"):
            raise httpx.ReadTimeout("response timed out", request=request)
        if request.method == "GET" and path.endswith("/topics/topic-new"):
            return _topic_response(
                "topic-new", current_task_id="task-first-turn", current_task_status="waiting"
            )
        if path.endswith("/messages"):
            return _messages_response([])
        if path.endswith("/tasks/task-first-turn"):
            return httpx.Response(
                200, json={"task_id": "task-first-turn", "task_status": "waiting"}
            )
        raise AssertionError(path)

    _install_transport(monkeypatch, handler)
    base = _endpoint(session["id"])
    lost = client.post(base + "/messages", json={"content": "one", "metadata": {}})
    assert lost.status_code == 503
    assert _session_row(client, session["id"]).dataagent_topic_id == "topic-new"

    # Refresh reads DataAgent topic directly and recovers the running task.
    refreshed = client.get(base)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["run"]["task_id"] == "task-first-turn"
    assert refreshed.json()["run"]["status"] == "queued"


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"permission_mode": "plan"}, "plan"),
        ({"permission_mode": "acceptEdits"}, "acceptEdits"),
        (None, "plan"),
    ],
)
def test_permission_mode_accepts_plan_and_accept_edits_defaulting_to_plan(
    client, monkeypatch, settings, expected
):
    _configure(client)
    # Unified conversation mode: legacy mode='chat' still uses permission_mode.
    session = _create_session(client, mode="chat")
    delivered: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-1"})
        if request.url.path.endswith("/deliver-message"):
            delivered.append(_json_request(request))
            return httpx.Response(200, json={"task_id": "task-1", "task_status": "waiting"})
        raise AssertionError(request.url.path)

    _install_transport(monkeypatch, handler)
    payload = {"content": "确认虚构订单范围"}
    if settings is not None:
        payload["settings"] = settings
    response = client.post(_endpoint(session["id"]) + "/messages", json=payload)
    assert response.status_code == 202, response.text
    assert delivered[-1]["permission_mode"] == expected


@pytest.mark.parametrize("bad_mode", ["default", "bypassPermissions", "dontAsk"])
def test_permission_mode_rejects_removed_and_unknown_values(client, bad_mode):
    _configure(client)
    session = _create_session(client)
    response = client.post(
        _endpoint(session["id"]) + "/messages",
        json={"content": "确认虚构订单范围", "settings": {"permission_mode": bad_mode}},
    )
    assert response.status_code == 422


def test_request_schema_exposes_attachments_and_ignores_extra_metadata(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    delivered: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-1"})
        delivered.append(_json_request(request))
        return httpx.Response(200, json={"task_id": "task-1", "task_status": "waiting"})

    _install_transport(monkeypatch, handler)
    response = client.post(
        _endpoint(session["id"]) + "/messages",
        json={
            "content": "hello",
            "metadata": {"mode": "not-valid", "secret": "discard-me"},
            "revision": 999,
        },
    )
    assert response.status_code == 202, response.text
    assert "discard-me" not in delivered[0]["content"]
    assert delivered[0]["permission_mode"] == "plan"

    schema = client.get("/openapi.json").json()
    request_schema = schema["components"]["schemas"]["ConversationMessageRequest"]
    assert set(request_schema["properties"]) == {
        "content",
        "attachments",
        "metadata",
        "settings",
    }


def test_events_pass_through_frames_resubscribe_and_emit_done(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    _set_session(client, session["id"], dataagent_topic_id="topic-1")
    stream_count = 0
    task_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal stream_count, task_count
        if request.url.path.endswith("/topics/topic-1"):
            return _topic_response(
                "topic-1", current_task_id="task-1", current_task_status="running"
            )
        if request.url.path.endswith("/sdk-events/stream"):
            stream_count += 1
            if stream_count == 1:
                return httpx.Response(200, content=b'data: {"seq_id":1,"type":"delta"}\n\n')
            return httpx.Response(200, content=b"")
        if request.url.path.endswith("/tasks/task-1"):
            task_count += 1
            status = "running" if task_count == 1 else "finished"
            return httpx.Response(
                200,
                json={
                    "task_id": "task-1",
                    "task_status": status,
                    "finished_at": "2026-12-01T09:05:00Z" if status == "finished" else None,
                },
            )
        raise AssertionError(request.url.path)

    async def no_sleep(_delay):
        return None

    _install_transport(monkeypatch, handler)
    monkeypatch.setattr("ontofoundry_api.api.agent_conversation.asyncio.sleep", no_sleep)
    response = client.get(_endpoint(session["id"]) + "/events")
    assert response.status_code == 200, response.text
    body = response.text
    assert 'event: agent-event\ndata: {"seq_id":1,"type":"delta"}\n\n' in body
    assert ": ping\n\n" in body
    assert "event: done\n" in body
    done = json.loads(body.split("event: done\ndata: ", 1)[1].split("\n\n", 1)[0])
    assert done["task_id"] == "task-1"
    assert done["status"] == "finished"
    assert done["finished_at"] == "2026-12-01T09:05:00Z"
    assert stream_count == 2


def test_events_back_off_when_active_stream_repeatedly_ends_empty(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    _set_session(client, session["id"], dataagent_topic_id="topic-1")
    task_count = 0
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal task_count
        if request.url.path.endswith("/topics/topic-1"):
            return _topic_response(
                "topic-1", current_task_id="task-1", current_task_status="running"
            )
        if request.url.path.endswith("/sdk-events/stream"):
            return httpx.Response(200, content=b"")
        if request.url.path.endswith("/tasks/task-1"):
            task_count += 1
            status = "running" if task_count <= 3 else "finished"
            return httpx.Response(200, json={"task_id": "task-1", "task_status": status})
        raise AssertionError(request.url.path)

    async def record_sleep(delay):
        delays.append(delay)

    _install_transport(monkeypatch, handler)
    monkeypatch.setattr(
        "ontofoundry_api.api.agent_conversation.asyncio.sleep", record_sleep
    )
    response = client.get(_endpoint(session["id"]) + "/events")
    assert response.status_code == 200, response.text
    assert "event: done" in response.text
    assert delays == [0.25, 0.5, 1.0]


@pytest.mark.parametrize(
    ("upstream", "expected"),
    [
        ("waiting", "queued"),
        ("running", "running"),
        ("waiting_input", "waiting_input"),
        ("waiting_permission", "waiting_permission"),
        ("finished", "finished"),
        ("error", "failed"),
        ("suspended", "cancelled"),
        (None, "failed"),
    ],
)
def test_status_mapping_contract(upstream, expected):
    assert to_run_status(upstream) == expected


def test_files_endpoint_distinguishes_platform_materials_and_dataagent_files(
    client, monkeypatch
):
    material = _upload_material(client, "星湾规范.md", b"# \xe6\x98\x9f\xe6\xb9\xbe\xe8\xa7\x84\xe8\x8c\x83\n")
    session = _create_session(client)
    base = _endpoint(session["id"])

    # Platform materials work even before DataAgent is configured or topic created.
    by_full_path = client.get(base + f"/files/materials/{material['id']}/星湾规范.md")
    assert by_full_path.status_code == 200, by_full_path.text
    assert by_full_path.content == b"# \xe6\x98\x9f\xe6\xb9\xbe\xe8\xa7\x84\xe8\x8c\x83\n"
    assert by_full_path.headers["content-type"].startswith("text/markdown")

    by_id_only = client.get(base + f"/files/materials/{material['id']}")
    assert by_id_only.status_code == 200, by_id_only.text
    assert by_id_only.content == b"# \xe6\x98\x9f\xe6\xb9\xbe\xe8\xa7\x84\xe8\x8c\x83\n"

    # Missing or cross-workspace material returns 404; traversal returns 400.
    assert client.get(base + f"/files/materials/{uuid4()}").status_code == 404
    assert client.get(base + "/files/materials/%2e%2e/output/secret").status_code == 400

    # Non-material paths proxy to DataAgent topic files.
    _configure(client)
    _set_session(client, session["id"], dataagent_topic_id="topic-1")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/topics/topic-1/files/output/result.bin")
        return httpx.Response(
            200,
            content=b"\x00\x01result",
            headers={"Content-Type": "application/x-result"},
        )

    _install_transport(monkeypatch, handler)
    proxied = client.get(base + "/files/output/result.bin")
    assert proxied.status_code == 200
    assert proxied.content == b"\x00\x01result"
    assert proxied.headers["content-type"] == "application/x-result"


def test_cancel_and_interactions_dispatch_by_kind_and_verify_topic_task(
    client, monkeypatch
):
    _configure(client)
    session = _create_session(client)
    _set_session(client, session["id"], dataagent_topic_id="topic-1")
    requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/topics/topic-1"):
            return _topic_response(
                "topic-1", current_task_id="task-1", current_task_status="waiting_permission"
            )
        requests.append((request.url.path, _json_request(request)))
        if request.url.path.endswith("/permission-decision"):
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/question-answer"):
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"task_id": "task-1", "task_status": "suspended"})

    _install_transport(monkeypatch, handler)
    base = _endpoint(session["id"])

    # Task belonging to another run/session is rejected before reaching DataAgent.
    mismatch = client.post(base + "/cancel", json={"task_id": "task-other"})
    assert mismatch.status_code == 409

    permission = client.post(
        base + "/interactions",
        json={
            "task_id": "task-1",
            "kind": "permission",
            "request_id": "p-1",
            "payload": {"decision": "allow"},
        },
    )
    question = client.post(
        base + "/interactions",
        json={
            "task_id": "task-1",
            "kind": "question",
            "request_id": "q-1",
            "payload": {"answers": [{"value": "yes"}]},
        },
    )
    cancelled = client.post(base + "/cancel", json={"task_id": "task-1"})

    assert permission.json() == {"ok": True}
    assert question.json() == {"ok": True}
    assert cancelled.json()["status"] == "cancelled"
    assert [path.rsplit("/", 1)[-1] for path, _ in requests] == [
        "permission-decision",
        "question-answer",
        "cancel",
    ]


def test_only_the_session_creator_sends_and_reads_go_as_the_creator(client, monkeypatch):
    from ontofoundry_api.db_models import UserRecord

    _configure(client)
    session = _create_session(client)
    assert session["created_by"]
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["X-DataAgent-User-Id"])
        raise AssertionError("a refused send must not reach DataAgent")

    _install_transport(monkeypatch, handler)
    with client.app.state.session_factory() as db:
        other = UserRecord(
            id=str(uuid4()), username="colleague", display_name="同事", email=None
        )
        db.add(other)
        db.flush()
        db.execute(
            update(ModelingSessionRecord)
            .where(ModelingSessionRecord.id == session["id"])
            .values(created_by=other.id)
        )
        db.commit()

    refused = client.post(
        _endpoint(session["id"]) + "/messages", json={"content": "hello", "metadata": {}}
    )
    assert refused.status_code == 403
    assert "只有会话创建人" in refused.text
    assert seen == []
    read = client.get(ROOT + f"/sessions/{session['id']}")
    assert read.status_code == 200
    assert read.json()["created_by"] == other.id


def test_session_reads_do_not_sync_runs_against_dataagent(client, monkeypatch):
    _configure(client)
    session = _create_session(client)
    _set_session(
        client,
        session["id"],
        task_status="running",
        dataagent_topic_id="topic-1",
        dataagent_task_id="task-1",
    )

    def forbidden(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"session reads must not call DataAgent: {request.url}")

    _install_transport(monkeypatch, forbidden)
    assert client.get(ROOT + "/sessions").status_code == 200
    assert client.get(ROOT + f"/sessions/{session['id']}").status_code == 200


def test_present_messages_restores_attachments_from_blocks_without_db():
    messages = [
        {
            "message_id": "m-1",
            "sender_type": "user",
            "content": "",
            "blocks": [
                {
                    "type": "text",
                    "text": (
                        "[OntoFoundry 会话]\nsession_id: sess-1\n"
                        "本条消息附带材料：\n"
                        "- 《说明.md》（mat-1）\n\n"
                        "[用户消息]\n请帮我看下"
                    ),
                }
            ],
        }
    ]
    presented = present_messages(messages)
    assert presented[0]["blocks"][0]["text"] == "请帮我看下"
    assert presented[0]["attachments"] == [
        {
            "name": "说明.md",
            "relPath": "materials/mat-1/说明.md",
            "mediaType": "text/markdown",
        }
    ]


def test_legacy_running_session_with_finished_upstream_can_edit_and_publish(
    client, monkeypatch
):
    _configure(client)
    session = _create_session(client)
    _set_session(
        client,
        session["id"],
        task_status="running",
        result_state="",
        dataagent_topic_id="topic-legacy",
        dataagent_task_id="task-legacy",
        dataagent_task_mode="model",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/topics/topic-legacy"):
            return _topic_response(
                "topic-legacy",
                current_task_id="task-legacy",
                current_task_status="finished",
            )
        if request.url.path.endswith("/messages"):
            return _messages_response([])
        if request.url.path.endswith("/tasks/task-legacy"):
            return httpx.Response(
                200, json={"task_id": "task-legacy", "task_status": "finished"}
            )
        raise AssertionError(request.url.path)

    _install_transport(monkeypatch, handler)

    from test_modeling import publish, save

    snap = client.get(_endpoint(session["id"]))
    assert snap.status_code == 200, snap.text
    assert snap.json()["run"]["status"] == "finished"

    draft = session["draft"]
    draft["object_types"][0]["description"] = "旧会话恢复后编辑"
    saved = save(client, session, draft)
    assert saved.status_code == 200, saved.text
    updated = saved.json()

    published = publish(client, updated)
    assert published.status_code == 200, published.text
    assert published.json()["version"]["status"] == "published"


def test_read_material_on_deleted_attachment_returns_clear_non_fatal_message(
    client, monkeypatch
):
    _configure(client)
    client.app.state.settings.modeling_mcp_token = "test-modeling-token"
    session = _create_session(client)
    material = _upload_material(client, "待删除附件.md", b"# \xe5\x86\x85\xe5\xae\xb9\n")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-del"})
        if request.url.path.endswith("/deliver-message"):
            return httpx.Response(200, json={"task_id": "task-del", "task_status": "waiting"})
        raise AssertionError(request.url.path)

    _install_transport(monkeypatch, handler)
    sent = client.post(
        _endpoint(session["id"]) + "/messages",
        json={"content": "请读这份材料", "attachments": [material["id"]]},
    )
    assert sent.status_code == 202, sent.text

    deleted = client.delete(ROOT + f"/materials/{material['id']}")
    assert deleted.status_code == 204, deleted.text

    mcp_resp = client.post(
        "/api/v1/mcp/modeling",
        headers={
            "Authorization": "Bearer test-modeling-token",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "read_material",
                "arguments": {
                    "session_id": session["id"],
                    "material_id": material["id"],
                },
            },
        },
    )
    assert mcp_resp.status_code == 200, mcp_resp.text
    result = mcp_resp.json()["result"]
    assert result["isError"] is False
    error = result["structuredContent"]["errors"][0]
    assert error["code"] == "material_not_found"
    assert "材料已删除" in error["message"]


def test_two_independent_workers_serialize_send_via_db_lock(client, monkeypatch):
    """Two separate FastAPI app instances sharing one DB cannot both deliver."""
    from fastapi.testclient import TestClient

    from ontofoundry_api.main import create_app

    _configure(client)
    session = _create_session(client)
    # Create a second independent app instance (distinct app.state) on the same DB.
    worker_b_app = create_app(client.app.state.settings)
    worker_b = TestClient(worker_b_app)

    state_lock = threading.Lock()
    topic_created = 0
    deliveries: list[dict] = []
    topic_status: str | None = None
    first_deliver_entered = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal topic_created, topic_status
        path = request.url.path
        if request.method == "POST" and path.endswith("/topics"):
            with state_lock:
                topic_created += 1
                tid = f"topic-{topic_created}"
            return httpx.Response(200, json={"topic_id": tid})
        if request.method == "GET" and "/topics/topic-" in path:
            with state_lock:
                status = topic_status
            return _topic_response(
                "topic-1",
                current_task_id="task-1" if status else None,
                current_task_status=status,
            )
        if path.endswith("/deliver-message"):
            first_deliver_entered.set()
            time.sleep(0.15)
            payload = _json_request(request)
            with state_lock:
                deliveries.append(payload)
                topic_status = "waiting"
            return httpx.Response(
                200, json={"task_id": f"task-{len(deliveries)}", "task_status": "waiting"}
            )
        raise AssertionError(path)

    _install_transport(monkeypatch, handler)
    url = _endpoint(session["id"]) + "/messages"

    def send_plan():
        return client.post(
            url, json={"content": "计划模式请求", "settings": {"permission_mode": "plan"}}
        )

    def send_accept():
        first_deliver_entered.wait(timeout=2.0)
        return worker_b.post(
            url,
            json={"content": "自动写入请求", "settings": {"permission_mode": "acceptEdits"}},
        )

    with worker_b, ThreadPoolExecutor(max_workers=2) as executor:
        f1 = executor.submit(send_plan)
        f2 = executor.submit(send_accept)
        r1, r2 = f1.result(), f2.result()

    assert r1.status_code == 202, r1.text
    assert r2.status_code == 409, r2.text
    assert r2.json()["error"]["code"] == "SESSION_RUNNING"
    assert topic_created == 1
    assert len(deliveries) == 1
    assert deliveries[0]["permission_mode"] == "plan"


def test_events_with_task_id_reconnects_to_original_task_and_rejects_foreign_topic(
    client, monkeypatch
):
    _configure(client)
    session = _create_session(client)
    _set_session(client, session["id"], dataagent_topic_id="topic-1")
    streamed_tasks: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/tasks/task-a"):
            return httpx.Response(
                200,
                json={
                    "task_id": "task-a",
                    "topic_id": "topic-1",
                    "task_status": "finished",
                },
            )
        if path.endswith("/tasks/task-foreign"):
            return httpx.Response(
                200,
                json={
                    "task_id": "task-foreign",
                    "topic_id": "topic-other",
                    "task_status": "running",
                },
            )
        if path.endswith("/tasks/task-a/sdk-events/stream"):
            streamed_tasks.append(("task-a", str(request.url.params.get("after_id"))))
            return httpx.Response(200, content=b'data: {"seq_id":6,"type":"delta"}\n\n')
        if path.endswith("/topics/topic-1"):
            return _topic_response(
                "topic-1", current_task_id="task-b", current_task_status="running"
            )
        raise AssertionError(path)

    _install_transport(monkeypatch, handler)
    base = _endpoint(session["id"])

    # Reconnecting with task_id=task-a streams task-a even though topic moved to task-b.
    res = client.get(base + "/events", params={"task_id": "task-a", "after_id": 5})
    assert res.status_code == 200, res.text
    assert streamed_tasks == [("task-a", "5")]
    done = json.loads(res.text.split("event: done\ndata: ", 1)[1].split("\n\n", 1)[0])
    assert done["task_id"] == "task-a"
    assert done["status"] == "finished"

    # A task from another topic is refused with 409.
    foreign = client.get(base + "/events", params={"task_id": "task-foreign"})
    assert foreign.status_code == 409


def test_attachment_only_filename_containing_marker_survives_dataagent_trim(
    client, monkeypatch
):
    _configure(client)
    session = _create_session(client)
    material = _upload_material(client, "需求[用户消息].md", b"# \xe8\x99\x9a\xe6\x9e\x84\n")
    messages: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/topics"):
            return httpx.Response(200, json={"topic_id": "topic-mark"})
        if request.method == "GET" and path.endswith("/topics/topic-mark"):
            return _topic_response("topic-mark")
        if path.endswith("/deliver-message"):
            payload = _json_request(request)
            # Simulate DataAgent trimming trailing newline from persisted user message.
            messages.append(
                {
                    "message_id": "msg-mark",
                    "topic_id": "topic-mark",
                    "sender_type": "user",
                    "type": "text",
                    "content": payload["content"].strip(),
                    "seq_id": 1,
                }
            )
            return httpx.Response(200, json={"task_id": "task-mark", "task_status": "waiting"})
        if path.endswith("/topics/topic-mark/messages"):
            return _messages_response(messages)
        raise AssertionError(path)

    _install_transport(monkeypatch, handler)
    base = _endpoint(session["id"])
    sent = client.post(
        base + "/messages",
        json={"content": "", "attachments": [material["id"]]},
    )
    assert sent.status_code == 202, sent.text

    refreshed = client.get(base)
    assert refreshed.status_code == 200, refreshed.text
    msg = refreshed.json()["messages"][0]
    assert msg["content"] == ""
    assert msg["attachments"] == [
        {
            "name": "需求[用户消息].md",
            "relPath": f"materials/{material['id']}/需求[用户消息].md",
            "mediaType": "text/markdown",
            "size": material["byte_size"],
        }
    ]
