"""Shared helpers for legacy proposal-submission tests (removed in Phase 3)."""

from __future__ import annotations

import json

from ontofoundry_api.db_models import ModelingSessionRecord

RUN_TOKEN = "0123456789abcdef0123456789abcdef"
TASK_ID = "task-model-1"


def row(client, session_id: str) -> ModelingSessionRecord:
    with client.app.state.session_factory() as db:
        item = db.get(ModelingSessionRecord, session_id)
        assert item is not None
        db.expunge(item)
        return item


def submit(client, session_id: str, value):
    """Submit `value` as the running agent would, keeping the task status."""
    from ontofoundry_api.services.proposal_submit import submit_result

    raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
    with client.app.state.session_factory() as db:
        item = db.get(ModelingSessionRecord, session_id)
        status, workspace_id, run_token = item.task_status, item.workspace_id, item.dataagent_run_token
        item.task_status = "running"
        db.commit()
        report = submit_result(db, client.app.state.settings, workspace_id, session_id, run_token, raw)
    with client.app.state.session_factory() as db:
        db.get(ModelingSessionRecord, session_id).task_status = status
        db.commit()
    return report
