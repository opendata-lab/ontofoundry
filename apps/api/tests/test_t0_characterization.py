"""Core publication refuses stale requests without partial writes."""

from test_modeling import ROOT, create_session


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
