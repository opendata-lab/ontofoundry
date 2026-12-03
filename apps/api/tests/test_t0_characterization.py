"""Core publication refuses stale requests and active runs without partial writes."""

import pytest
from test_modeling import ROOT, create_session, publish, save

from ontofoundry_api.db_models import ModelingSessionRecord


@pytest.mark.parametrize(
    "status", ["submitting", "queued", "running", "waiting_input", "waiting_permission"]
)
def test_legacy_run_status_columns_do_not_block_draft_edits_or_publish(client, status):
    """Phase 2 ignores stale task_status columns left by pre-upgrade runs."""
    s = create_session(client)
    with client.app.state.session_factory() as db:
        row = db.get(ModelingSessionRecord, s["id"])
        row.task_status = status
        row.run_manifest_json = {"result_contract": "proposals"}
        db.commit()
    s["draft"]["object_types"][0]["description"] = "旧运行列不阻塞编辑"
    saved = save(client, s, s["draft"])
    assert saved.status_code == 200, saved.text
    published = publish(client, saved.json())
    assert published.status_code == 200, published.text


def test_old_publish_envelope_rejected(client):
    s = create_session(client)
    assert (
        client.post(
            ROOT + f"/sessions/{s['id']}/publish", json={"revision": s["revision"]}
        ).status_code
        == 422
    )
    assert (
        client.post(
            ROOT + f"/sessions/{s['id']}/publish-preview",
            json={"expected_session_revision": s["revision"] - 1},
        ).status_code
        == 409
    )
