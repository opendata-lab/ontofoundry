"""Thin integration client for the OntoFoundry Agent master service.

OntoFoundry remains authoritative for workspaces, version drafts and publishing.
DataAgent owns the conversation/runtime lifecycle, including its
PostgreSQL task store, Redis coordinator, Pi cell and replayable AgentEvent stream.
This module intentionally translates only at that product boundary instead of
re-implementing an agent loop in the platform API.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from ontofoundry_api.logging_config import request_id_var

ACTIVE_TASK_STATUSES = {
    "queued",
    "waiting",
    "running",
    "waiting_input",
    "waiting_permission",
}
SUCCESS_TASK_STATUSES = {"finished", "success", "completed"}
CANCELLED_TASK_STATUSES = {"cancelled", "canceled", "suspended"}

_TASK_TO_RUN_STATUS = {
    "waiting": "queued",
    "running": "running",
    "waiting_input": "waiting_input",
    "waiting_permission": "waiting_permission",
    "finished": "finished",
    "error": "failed",
    "suspended": "cancelled",
}


def to_run_status(task_status: str | None) -> str:
    """Translate a DataAgent task state into the Agent Conversation SDK run state."""
    return _TASK_TO_RUN_STATUS.get(str(task_status or "").strip().lower(), "failed")


class DataAgentError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 502, hint: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.hint = hint


def require_dataagent_configuration(base_url: str) -> None:
    if not base_url.strip():
        raise DataAgentError(
            "DataAgent 未配置",
            status_code=503,
            hint="设置 ONTOFOUNDRY_DATAAGENT_BASE_URL 后重启",
        )


def dataagent_client(settings: Any, username: str) -> DataAgentClient:
    return DataAgentClient(
        settings.dataagent_base_url,
        prefix=settings.dataagent_api_prefix,
        website_id=settings.dataagent_website_id,
        username=username,
        timeout_seconds=settings.dataagent_request_timeout_seconds,
    )


def session_client(app: Any, session_id: str) -> DataAgentClient:
    """The client for one modeling session: DataAgent sees its creator.

    DataAgent has no shared conversations, so every call about a session,
    including a read another member triggers, is made as the session creator.
    """
    from ontofoundry_api.db_models import ModelingSessionRecord, UserRecord

    with app.state.session_factory() as db:
        item = db.get(ModelingSessionRecord, session_id)
        owner = db.get(UserRecord, item.created_by) if item is not None else None
        if owner is None:
            raise DataAgentError("建模会话缺少创建人，无法访问 DataAgent", status_code=409)
        username = owner.username
    return dataagent_client(app.state.settings, username)


class DataAgentClient:
    def __init__(
        self,
        base_url: str,
        *,
        prefix: str,
        website_id: str,
        username: str,
        timeout_seconds: int = 30,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.prefix = "/" + prefix.strip("/")
        self.website_id = website_id
        # DataAgent attributes every request to this OntoFoundry user; a
        # modeling session always acts as its creator.
        self.username = username
        self.timeout = httpx.Timeout(timeout_seconds)

    @property
    def headers(self) -> dict[str, str]:
        headers = {
            "X-DataAgent-Client": "widget",
            "X-DataAgent-Website-Id": self.website_id,
            "X-DataAgent-User-Id": self.username,
        }
        # Carry the caller's id so both services' logs share it.
        request_id = request_id_var.get()
        if request_id:
            headers["X-Request-ID"] = request_id
        return headers

    async def _json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        require_dataagent_configuration(self.base_url)
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url, timeout=self.timeout
            ) as client:
                response = await client.request(
                    method,
                    path,
                    json=json_body,
                    files=files,
                    params=params,
                    headers=self.headers,
                )
        except httpx.HTTPError as exc:
            raise DataAgentError(
                "无法连接 DataAgent",
                status_code=503,
                hint=f"检查地址与网络连通性；当前地址 {self.base_url}",
            ) from exc
        if response.is_error:
            try:
                payload = response.json()
                detail = payload.get("detail") or payload.get("message") or response.text
                if isinstance(detail, dict):
                    detail = detail.get("message") or json.dumps(detail, ensure_ascii=False)
            except (ValueError, AttributeError):
                detail = response.text
            normalized_detail = str(detail or "").lower()
            if response.status_code == 403 and "site is not allowed" in normalized_detail:
                raise DataAgentError(
                    "DataAgent 拒绝了本站点",
                    status_code=502,
                    hint=(f"在管理端 → Widget 接入设置中放行 website_id={self.website_id}"),
                )
            raise DataAgentError(
                f"DataAgent 请求失败 ({response.status_code}): {detail or response.reason_phrase}",
                status_code=503 if response.status_code >= 500 else response.status_code,
            )
        payload = response.json()
        if isinstance(payload, dict) and payload.get("code") == 200 and "data" in payload:
            payload = payload["data"]
        if not isinstance(payload, dict):
            raise DataAgentError("DataAgent 返回了非对象 JSON")
        return payload

    async def create_topic(self, title: str, agent_id: str) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"{self.prefix}/topics",
            json_body={"title": title, "agent_id": agent_id},
        )

    async def topic(self, topic_id: str) -> dict[str, Any]:
        return await self._json("GET", f"{self.prefix}/topics/{topic_id}")

    async def delete_topic(self, topic_id: str) -> dict[str, Any]:
        return await self._json("DELETE", f"{self.prefix}/topics/{topic_id}")

    async def messages(self, topic_id: str) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        page = 1
        page_size = 500
        while True:
            payload = await self._json(
                "GET",
                f"{self.prefix}/topics/{topic_id}/messages",
                params={"page": page, "page_size": page_size, "order": "asc"},
            )
            items = payload.get("items")
            if not isinstance(items, list) or any(
                not isinstance(item, dict) for item in items
            ):
                raise DataAgentError("DataAgent 历史消息返回格式错误")
            result.extend(items)
            total = int(payload.get("total") or 0)
            if not items or (total and len(result) >= total) or len(items) < page_size:
                return result
            page += 1

    async def upload(
        self, topic_id: str, name: str, content: bytes, media_type: str
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"{self.prefix}/topics/{topic_id}/files",
            files={"file": (Path(name).name, content, media_type)},
        )

    async def download(self, topic_id: str, rel_path: str) -> tuple[bytes, str]:
        require_dataagent_configuration(self.base_url)
        path = f"{self.prefix}/topics/{topic_id}/files/{rel_path.lstrip('/')}"
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url, timeout=self.timeout
            ) as client:
                response = await client.get(path, headers=self.headers)
        except httpx.HTTPError as exc:
            raise DataAgentError(
                "无法连接 DataAgent",
                status_code=503,
                hint=f"检查地址与网络连通性；当前地址 {self.base_url}",
            ) from exc
        if response.is_error:
            raise DataAgentError(
                f"DataAgent 文件下载失败 ({response.status_code}): {response.text}",
                status_code=503 if response.status_code >= 500 else response.status_code,
            )
        return response.content, response.headers.get(
            "content-type", "application/octet-stream"
        )

    async def deliver(
        self,
        *,
        topic_id: str,
        content: str,
        agent_id: str,
        permission_mode: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "topic_id": topic_id,
            "content": content,
            "agent_id": agent_id,
            "debug": False,
        }
        if permission_mode:
            body["permission_mode"] = permission_mode
        return await self._json("POST", f"{self.prefix}/tasks/deliver-message", json_body=body)

    async def task(self, task_id: str) -> dict[str, Any]:
        return await self._json("GET", f"{self.prefix}/tasks/{task_id}")

    async def task_message(self, task_id: str) -> dict[str, Any]:
        return await self._json("GET", f"{self.prefix}/tasks/{task_id}/message")

    async def cancel(self, task_id: str) -> dict[str, Any]:
        return await self._json(
            "POST", f"{self.prefix}/tasks/{task_id}/cancel", json_body={}
        )

    async def permission_decision(
        self, task_id: str, request_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"{self.prefix}/tasks/{task_id}/permission-decision",
            json_body={**payload, "request_id": request_id},
        )

    async def question_answer(
        self, task_id: str, request_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"{self.prefix}/tasks/{task_id}/question-answer",
            json_body={**payload, "request_id": request_id},
        )

    async def agent_profile(self, agent_id: str) -> dict[str, Any]:
        try:
            return await self._json("GET", f"/api/v1/dataagent/agents/{agent_id}")
        except DataAgentError as exc:
            if exc.status_code != 404:
                raise
            raise DataAgentError(
                "DataAgent 上找不到该 Agent",
                status_code=502,
                hint=(
                    f"创建 agent_id={agent_id}、安装 ontology-discovery 与 entity-extraction Skill，"
                    "并确认其可见性允许 Widget 访问"
                ),
            ) from exc

    async def stream(self, task_id: str, after_id: int = 0) -> AsyncIterator[bytes]:
        require_dataagent_configuration(self.base_url)
        timeout = httpx.Timeout(
            connect=self.timeout.connect,
            read=None,
            write=self.timeout.write,
            pool=self.timeout.pool,
        )
        try:
            async with (
                httpx.AsyncClient(base_url=self.base_url, timeout=timeout) as client,
                client.stream(
                    "GET",
                    f"{self.prefix}/tasks/{task_id}/sdk-events/stream",
                    params={"after_id": max(0, after_id)},
                    headers={**self.headers, "Accept": "text/event-stream"},
                ) as response,
            ):
                if response.is_error:
                    body = await response.aread()
                    raise DataAgentError(
                        f"DataAgent 事件流失败 ({response.status_code}): "
                        + body.decode("utf-8", errors="replace")
                    )
                async for chunk in response.aiter_bytes():
                    if chunk:
                        yield chunk
        except DataAgentError:
            raise
        except httpx.HTTPError as exc:
            raise DataAgentError(
                "无法连接 DataAgent",
                status_code=503,
                hint=f"检查地址与网络连通性；当前地址 {self.base_url}",
            ) from exc


SESSION_HEADER_MARK = "[OntoFoundry 会话]"
PERMISSION_MODE_HEADER_PREFIX = "权限模式:"
PERMISSION_MODE_LABELS: dict[str, str] = {
    "plan": "计划",
    "acceptEdits": "自动写入",
}
ATTACHMENT_HEADER_MARK = "本条消息附带材料："
USER_MESSAGE_MARK = "[用户消息]\n"
_ATTACHMENT_LINE_RE = re.compile(r"^-\s*《(.+)》（([^（）\s]+)）\s*$")
# Match `[用户消息]` only as a standalone line (with or without a trailing
# newline, since DataAgent trims trailing whitespace on attachment-only turns),
# so a filename containing `[用户消息]` inside the attachment list never splits
# the platform header.
_USER_MESSAGE_LINE_RE = re.compile(r"(?:^|\r?\n)\[用户消息\](?:\r?\n|$)")


def build_turn_prompt(
    content: str,
    *,
    session_id: str,
    permission_mode: str = "plan",
    attachments: list[dict[str, str]] | None = None,
) -> str:
    """Wrap a user turn with session id, permission mode, and attached material references."""
    mode_key = (permission_mode or "plan").strip() or "plan"
    mode_label = PERMISSION_MODE_LABELS.get(mode_key, mode_key)
    lines = [
        SESSION_HEADER_MARK,
        f"session_id: {session_id}",
        f"{PERMISSION_MODE_HEADER_PREFIX} {mode_label}（{mode_key}）",
    ]
    if attachments:
        lines.append(ATTACHMENT_HEADER_MARK)
        for item in attachments:
            name = " ".join(str(item["name"]).splitlines()).strip()
            material_id = str(item["id"]).strip()
            lines.append(f"- 《{name}》（{material_id}）")
    header = "\n".join(lines)
    return f"{header}\n\n{USER_MESSAGE_MARK}{content}"


def has_turn_prompt_marker(raw: str) -> bool:
    return _USER_MESSAGE_LINE_RE.search(raw) is not None


def split_turn_prompt(raw: str) -> tuple[str, str]:
    """Split a forwarded prompt into (platform_header, user_content)."""
    match = _USER_MESSAGE_LINE_RE.search(raw)
    if match is None:
        return "", raw
    return raw[: match.start()], raw[match.end() :]


def parse_header_attachments(header: str) -> list[dict[str, str]]:
    """Restore attached material (name, id) pairs from a forwarded header."""
    if ATTACHMENT_HEADER_MARK not in header:
        return []
    found: list[dict[str, str]] = []
    in_section = False
    for raw_line in header.splitlines():
        line = raw_line.strip()
        if not in_section:
            if line == ATTACHMENT_HEADER_MARK:
                in_section = True
            continue
        if not line:
            break
        match = _ATTACHMENT_LINE_RE.match(line)
        if not match:
            break
        found.append({"name": match.group(1), "id": match.group(2)})
    return found
