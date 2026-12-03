"""Deprecated run-sync hooks kept as no-ops until Phase 3 cleanup.

OntoFoundry no longer tracks DataAgent runs or reconciles proposal result files
(design 2026-12-01, MM-04). Session endpoints still import these hooks until
Phase 3 removes them together with the legacy proposal layer.
"""

from __future__ import annotations

from ontofoundry_api.db_models import ModelingSessionRecord


def needs_run_sync(app, item: ModelingSessionRecord) -> bool:
    return False


async def sync_session_run(app, workspace_id: str, session_id: str) -> None:
    return None


async def settle_session_run(app, workspace_id: str, session_id: str) -> None:
    return None
