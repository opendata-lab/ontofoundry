"""Legacy run-scoped credentials retained until Phase 3 removes proposal submit.

Conversation turns no longer issue `ofrun.` credentials (design 2026-12-01,
MM-05). `verify` and `RunGrant` stay available while `api/proposals.py` and
`api/auth.py._run_principal` await Phase 3 deletion.
"""

from __future__ import annotations

from dataclasses import dataclass

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

PREFIX = "ofrun."
MAX_AGE_SECONDS = 12 * 3600


@dataclass(frozen=True)
class RunGrant:
    workspace_id: str
    session_id: str
    run_token: str
    version_id: str | None
    user_id: str


def _serializer(secret: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(secret, salt="ontofoundry-run-mcp-v1")


def issue(secret: str, grant: RunGrant) -> str:
    return PREFIX + _serializer(secret).dumps(
        {
            "w": grant.workspace_id,
            "s": grant.session_id,
            "r": grant.run_token,
            "v": grant.version_id,
            "u": grant.user_id,
        }
    )


def verify(secret: str, credential: str) -> RunGrant | None:
    if not credential.startswith(PREFIX):
        return None
    try:
        data = _serializer(secret).loads(credential[len(PREFIX) :], max_age=MAX_AGE_SECONDS)
    except (BadSignature, SignatureExpired):
        return None
    return RunGrant(data["w"], data["s"], data["r"], data.get("v"), data["u"])
