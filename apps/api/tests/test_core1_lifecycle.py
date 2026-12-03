"""All thirteen shared core examples publish without an exchange-format compiler."""

from uuid import uuid4

import pytest
from core1_fixtures import example_draft_json, example_names
from dataset_binding import bind_datasets
from test_modeling import published_snapshot, save


@pytest.mark.parametrize("name", example_names())
def test_all_examples_save_publish_read(client, name):
    wid = client.post(
        "/api/v1/workspaces",
        json={"name": "虚构验收" + uuid4().hex[:8], "slug": "fixture-" + uuid4().hex[:8]},
    ).json()["id"]
    root = f"/api/v1/workspaces/{wid}"
    session = client.post(root + "/sessions", json={}).json()
    draft = example_draft_json(name)
    draft["workspace_id"] = wid
    # Design-only evidence has no source files. This lifecycle test does not
    # claim evidence validation; dedicated tests create actual materials.
    for collection in (
        "object_types",
        "properties",
        "link_types",
        "rules",
        "metrics",
    ):
        for e in draft[collection]:
            e["evidence"] = []
    bind_datasets(client, draft, session["workspace_id"])
    saved = save(client, session, draft)
    assert saved.status_code == 200, saved.text
    session = saved.json()
    preview = client.post(
        root + f"/sessions/{session['id']}/publish-preview",
        json={"expected_session_revision": session["revision"]},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["validation"]["publishable"], body
    response = client.post(
        root + f"/sessions/{session['id']}/publish",
        json={
            "expected_session_revision": session["revision"],
            "expected_current_version_id": body["current_version_id"],
            "expected_merged_snapshot_sha256": body["merged_snapshot_sha256"],
            "expected_instance_change_sequence": body["instance_change_sequence"],
        },
    )
    assert response.status_code == 200, response.text
    assert (
        published_snapshot(client, root)
        == response.json()["session"]["draft"]
    )
