"""Repeatable DataAgent eval-instance preparation, MCP registration, and QA step runner.

Strictly isolated to the eval container (`dataagent-backend-eval` on :8902 by default).
Refuses to target port :8900 or the shared `dataagent-backend` container.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zipfile import ZipFile

FORBIDDEN_PORT = 8900
FORBIDDEN_CONTAINERS = frozenset({"dataagent-backend", "librechat-api"})
PROMPT_MARKER = "系统提示词："
MODELING_EXPECTED_TOOLS = frozenset(
    {
        "list_changes",
        "list_tables",
        "describe_tables",
        "read_material",
        "search_elements",
        "get_element",
        "apply_changes",
        "add_objects_from_tables",
    }
)
QA_EXPECTED_TOOLS = frozenset(
    {
        "search_ontology",
        "get_ontology",
        "search_objects",
        "resolve_entity",
        "get_object",
    }
)
ACTIVE_TASK_STATUSES = frozenset(
    {"queued", "pending", "running", "in_progress", "waiting_input", "waiting_permission"}
)


def parse_agent_system_prompt(md_path: Path) -> str:
    """Extract the system prompt body following `系统提示词：` in an agent spec file."""
    text = md_path.read_text(encoding="utf-8")
    idx = text.find(PROMPT_MARKER)
    if idx == -1:
        raise ValueError(f"Prompt marker {PROMPT_MARKER!r} not found in {md_path}")
    body = text[idx + len(PROMPT_MARKER) :].strip()
    if not body:
        raise ValueError(f"Empty system prompt in {md_path}")
    return body


def _port_of_url(url: str) -> int | None:
    return urllib.parse.urlsplit(url).port


@dataclass
class DataAgentEvalClient:
    base_url: str = "http://127.0.0.1:8902"
    container_name: str = "dataagent-backend-eval"
    website_id: str = "ontofoundry"
    user_id: str = "admin"
    skills_dir_in_container: str = "/app/.claude/skills"

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        if _port_of_url(self.base_url) == FORBIDDEN_PORT:
            raise ValueError(f"Refusing to target forbidden DataAgent port {FORBIDDEN_PORT}")
        if self.container_name in FORBIDDEN_CONTAINERS:
            raise ValueError(f"Refusing to touch forbidden container {self.container_name!r}")

    def request(
        self,
        path: str,
        *,
        method: str | None = None,
        body: Any = None,
        user_id: str | None = None,
        timeout: int = 30,
    ) -> Any:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Content-Type": "application/json",
            "X-DataAgent-Client": "widget",
            "X-DataAgent-Website-Id": self.website_id,
            "X-DataAgent-User-Id": user_id or self.user_id,
        }
        req = urllib.request.Request(
            self.base_url + path,
            data=payload,
            headers=headers,
            method=method or ("POST" if payload is not None else "GET"),
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:800]
            raise RuntimeError(f"DataAgent HTTP {exc.code} {method or 'GET'} {path}: {detail}") from None

    def wait_healthy(self, timeout_seconds: int = 60) -> None:
        deadline = time.monotonic() + timeout_seconds
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                res = self.request("/api/v1/nl2sql/health", timeout=5)
                if isinstance(res, dict):
                    return
            except (RuntimeError, urllib.error.URLError, OSError, TimeoutError) as exc:
                last_err = exc
            time.sleep(1.0)
        raise RuntimeError(f"DataAgent eval instance did not become healthy: {last_err}")

    def install_skills(self, repo_root: Path, private_dir: Path, python_bin: Path) -> dict[str, Any]:
        """Build and install `ontology-modeling` and `semantic-grounding` into the eval skills volume."""
        build_script = repo_root / "integrations" / "dataagent" / "build_packages.py"
        with tempfile.TemporaryDirectory(prefix="of-ff-skills-") as scratch:
            scratch_path = Path(scratch)
            dist_dir = scratch_path / "dist"
            stage_dir = scratch_path / "stage"
            stage_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [str(python_bin), str(build_script), "--output-dir", str(dist_dir)],
                check=True,
                capture_output=True,
                text=True,
            )
            for skill in ("ontology-modeling", "semantic-grounding"):
                with ZipFile(dist_dir / f"{skill}.zip") as zf:
                    zf.extractall(stage_dir)

            # Backup and remove retired legacy skills from the eval skills volume.
            backup_dir = private_dir / "retired-skills-backup"
            backup_dir.mkdir(parents=True, exist_ok=True)
            retired_removed: list[str] = []
            for legacy in ("ontology-discovery", "entity-extraction"):
                check = subprocess.run(
                    [
                        "docker",
                        "exec",
                        self.container_name,
                        "test",
                        "-d",
                        f"{self.skills_dir_in_container}/{legacy}",
                    ],
                    capture_output=True,
                    check=False,
                )
                if check.returncode == 0:
                    subprocess.run(
                        [
                            "docker",
                            "cp",
                            f"{self.container_name}:{self.skills_dir_in_container}/{legacy}",
                            str(backup_dir / legacy),
                        ],
                        check=False,
                        capture_output=True,
                    )
                    subprocess.run(
                        [
                            "docker",
                            "exec",
                            "-u",
                            "0",
                            self.container_name,
                            "rm",
                            "-rf",
                            f"{self.skills_dir_in_container}/{legacy}",
                        ],
                        check=True,
                        capture_output=True,
                    )
                    retired_removed.append(legacy)

            # Replace target skill directories cleanly.
            for skill in ("ontology-modeling", "semantic-grounding"):
                target_in_container = f"{self.skills_dir_in_container}/{skill}"
                subprocess.run(
                    [
                        "docker",
                        "exec",
                        "-u",
                        "0",
                        self.container_name,
                        "rm",
                        "-rf",
                        target_in_container,
                    ],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    [
                        "docker",
                        "cp",
                        str(stage_dir / skill),
                        f"{self.container_name}:{self.skills_dir_in_container}/",
                    ],
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    [
                        "docker",
                        "exec",
                        "-u",
                        "0",
                        self.container_name,
                        "chown",
                        "-R",
                        "dataagent:dataagent",
                        target_in_container,
                    ],
                    check=False,
                    capture_output=True,
                )

        # Check whether capabilities picked up the new skills; restart eval container only if needed.
        caps = self.request("/api/v1/dataagent/agents/capabilities")
        folders = {s.get("folder") for s in (caps.get("skills") or [])}
        restarted = False
        if not {"ontology-modeling", "semantic-grounding"}.issubset(folders) or (
            {"ontology-discovery", "entity-extraction"} & folders
        ):
            subprocess.run(["docker", "restart", self.container_name], check=True, capture_output=True)
            self.wait_healthy(timeout_seconds=90)
            restarted = True
            caps = self.request("/api/v1/dataagent/agents/capabilities")
            folders = {s.get("folder") for s in (caps.get("skills") or [])}

        if not {"ontology-modeling", "semantic-grounding"}.issubset(folders):
            raise RuntimeError(
                f"Expected ontology-modeling & semantic-grounding in capabilities, got {sorted(folders)}"
            )
        return {
            "retired_removed": retired_removed,
            "restarted_eval_container": restarted,
            "recognized_skills": sorted(str(f) for f in folders if f),
        }

    def list_agents(self) -> list[dict[str, Any]]:
        data = self.request("/api/v1/dataagent/agents")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return list(data.get("items") or data.get("agents") or [])
        return []

    def find_agent_id(self, agent_name: str) -> str:
        for item in self.list_agents():
            if item.get("name") == agent_name or item.get("agent_id") == agent_name:
                return str(item["agent_id"])
        raise RuntimeError(f"Agent {agent_name!r} not found in DataAgent eval instance")

    def list_mcp_servers(self) -> dict[str, dict[str, Any]]:
        data = self.request("/api/v1/dataagent/mcp/servers")
        configured = data.get("configured") if isinstance(data, dict) else []
        return {str(s["server_id"]): s for s in (configured or []) if isinstance(s, dict) and s.get("server_id")}

    def upsert_http_mcp_server(
        self,
        *,
        server_id: str,
        name: str,
        url: str,
        headers: dict[str, str] | None = None,
        description: str = "",
    ) -> dict[str, Any]:
        existing = self.list_mcp_servers()
        payload: dict[str, Any] = {
            "name": name,
            "transport": "http",
            "url": url,
            "headers": headers or {},
            "enabled": True,
            "description": description,
        }
        if server_id in existing:
            self.request(f"/api/v1/dataagent/mcp/servers/{server_id}", method="PATCH", body=payload)
        else:
            self.request(
                "/api/v1/dataagent/mcp/servers",
                method="POST",
                body={"server_id": server_id, **payload},
            )
        det = self.request(
            f"/api/v1/dataagent/mcp/servers/{server_id}/detections",
            method="POST",
            body={},
            timeout=30,
        )
        return det

    def sync_and_publish_agent(
        self,
        *,
        agent_id: str,
        name: str,
        system_prompt: str,
        skill_folders: list[str],
        mcp_server_ids: list[str],
        max_turns: int,
        plan_timeout_action: str = "park",
    ) -> dict[str, Any]:
        draft_before = self.request(f"/api/v1/dataagent/agents/{agent_id}/draft")
        expected_rev = int(draft_before["revision"])
        self.request(
            f"/api/v1/dataagent/agents/{agent_id}",
            method="PUT",
            body={
                "expected_revision": expected_rev,
                "name": name,
                "system_prompt": system_prompt,
                "skill_folders": skill_folders,
                "mcp_server_ids": mcp_server_ids,
                "max_turns": max_turns,
                "plan_timeout_action": plan_timeout_action,
            },
        )
        draft = self.request(f"/api/v1/dataagent/agents/{agent_id}/draft")
        revision = int(draft["revision"])
        if draft.get("has_changes", True):
            pub = self.request(
                f"/api/v1/dataagent/agents/{agent_id}/publish",
                method="POST",
                body={"expected_revision": revision},
            )
            return {"agent_id": agent_id, "revision": revision, "published": True, "response": pub}
        return {"agent_id": agent_id, "revision": revision, "published": False}

    def pick_deepseek_provider(self) -> tuple[str | None, str]:
        data = self.request("/api/v1/nl2sql-admin/providers")
        providers = data.get("providers") if isinstance(data, dict) else []
        for p in providers or []:
            if not isinstance(p, dict) or not p.get("enabled", True):
                continue
            enabled_models = p.get("enabled_models") or []
            if "deepseek-flash" in enabled_models:
                return str(p.get("provider_id") or ""), "deepseek-flash"
        return None, "deepseek-flash"

    def run_qa_question(
        self,
        *,
        qa_agent_id: str,
        question: str,
        timeout_seconds: int = 600,
    ) -> dict[str, Any]:
        """Create a fresh QA topic, ask one question, wait for completion, and return transcript."""
        started = time.monotonic()
        topic = self.request(
            "/api/v1/nl2sql/topics",
            method="POST",
            body={"title": "fullflow-e2e-qa", "agent_id": qa_agent_id},
        )
        topic_id = str(topic.get("topic_id") or topic.get("id"))
        provider_id, model = self.pick_deepseek_provider()
        deliver_body: dict[str, Any] = {
            "topic_id": topic_id,
            "content": question,
            "agent_id": qa_agent_id,
            "model": model,
            "permission_mode": "acceptEdits",
        }
        if provider_id:
            deliver_body["provider_id"] = provider_id

        delivered = self.request(
            "/api/v1/nl2sql/tasks/deliver-message",
            method="POST",
            body=deliver_body,
            timeout=60,
        )
        task_id = str(delivered.get("task_id") or delivered.get("id") or "")

        status = str(delivered.get("status") or delivered.get("task_status") or "running")
        task_snapshot: dict[str, Any] = delivered if isinstance(delivered, dict) else {}
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if task_id:
                task_snapshot = self.request(f"/api/v1/nl2sql/tasks/{task_id}", timeout=30)
                status = str(task_snapshot.get("status") or task_snapshot.get("task_status") or "")
                if status and status.lower() not in ACTIVE_TASK_STATUSES:
                    break
            time.sleep(2.0)
        else:
            raise TimeoutError(f"QA task {task_id} timed out after {timeout_seconds}s (status={status})")

        messages = self.request(f"/api/v1/nl2sql/topics/{topic_id}/messages", timeout=30)
        sdk_events: Any = None
        if task_id:
            try:
                sdk_events = self.request(f"/api/v1/nl2sql/tasks/{task_id}/sdk-events", timeout=30)
            except (RuntimeError, urllib.error.URLError, OSError, TimeoutError):
                sdk_events = None

        answer_text = extract_latest_assistant_text(messages)
        turns = count_model_turns(messages, sdk_events)
        duration_s = round(time.monotonic() - started, 2)
        return {
            "topic_id": topic_id,
            "task_id": task_id,
            "status": status,
            "duration_seconds": duration_s,
            "turns": turns,
            "answer_text": answer_text,
            "task": task_snapshot,
            "messages": messages,
            "sdk_events": sdk_events,
        }

    def fetch_topic_telemetry(self, topic_id: str, *, user_id: str | None = None) -> dict[str, Any]:
        """Fetch raw messages and turn counts for an existing DataAgent topic."""
        messages = self.request(
            f"/api/v1/nl2sql/topics/{topic_id}/messages",
            user_id=user_id,
            timeout=30,
        )
        return {
            "topic_id": topic_id,
            "messages": messages,
            "turns": count_model_turns(messages, None),
            "per_user_turn_counts": count_turns_per_user_prompt(messages),
        }


def _iter_message_list(messages: Any) -> list[dict[str, Any]]:
    if isinstance(messages, list):
        return [m for m in messages if isinstance(m, dict)]
    if isinstance(messages, dict):
        for key in ("items", "messages", "data"):
            val = messages.get(key)
            if isinstance(val, list):
                return [m for m in val if isinstance(m, dict)]
    return []


def extract_latest_assistant_text(messages: Any) -> str:
    items = _iter_message_list(messages)
    chunks: list[str] = []
    for msg in reversed(items):
        role = str(msg.get("role") or msg.get("sender_type") or "").lower()
        if role != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        blocks = msg.get("blocks") or msg.get("content_blocks") or (content if isinstance(content, list) else [])
        if isinstance(blocks, list):
            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                btype = str(blk.get("type") or blk.get("block_type") or "").lower()
                if btype in {"text", "markdown", "answer", "final"} or (not btype and "text" in blk):
                    t = blk.get("text") or blk.get("content")
                    if isinstance(t, str) and t.strip():
                        chunks.append(t.strip())
        if chunks:
            return "\n\n".join(chunks)
    return ""


def _blocks_turn_estimate(msg: dict[str, Any]) -> int:
    """Estimate LLM turns inside one assistant message from blocks or metadata."""
    meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
    for key in ("num_turns", "turns", "turn_count"):
        val = msg.get(key) or meta.get(key)
        if isinstance(val, int) and val > 0:
            return val
    blocks = msg.get("blocks") or msg.get("content_blocks")
    if isinstance(blocks, list) and blocks:
        # Count distinct assistant steps: every tool_use wave + final text.
        turns = 0
        in_tool_wave = False
        has_any = False
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or blk.get("block_type") or "").lower()
            if btype in {"tool_use", "tool_call", "mcp_tool_use"}:
                has_any = True
                if not in_tool_wave:
                    turns += 1
                    in_tool_wave = True
            elif btype in {"thinking", "text", "markdown"}:
                has_any = True
                if in_tool_wave:
                    in_tool_wave = False
        if has_any:
            return max(turns + (1 if not in_tool_wave else 0), 1)
    return 1


def count_model_turns(messages: Any, sdk_events: Any) -> int:
    """Count total model turns from SDK events (preferred) or assistant messages."""
    if isinstance(sdk_events, dict):
        events = sdk_events.get("events") or sdk_events.get("items") or []
    elif isinstance(sdk_events, list):
        events = sdk_events
    else:
        events = []

    if events:
        for ev in reversed(events):
            if not isinstance(ev, dict):
                continue
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
            for key in ("num_turns", "turns", "turn_count"):
                val = payload.get(key)
                if isinstance(val, int) and val > 0:
                    return val
        turn_starts = sum(
            1
            for ev in events
            if isinstance(ev, dict)
            and str(ev.get("event_type") or ev.get("type") or "").lower()
            in {"turn_start", "llm_request", "assistant_turn", "message_start"}
        )
        if turn_starts > 0:
            return turn_starts

    total = 0
    for msg in _iter_message_list(messages):
        role = str(msg.get("role") or msg.get("sender_type") or "").lower()
        if role == "assistant":
            total += _blocks_turn_estimate(msg)
    return total


def count_turns_per_user_prompt(messages: Any) -> list[int]:
    """Return estimated model turns grouped after each user message in chronological order."""
    groups: list[int] = []
    current = 0
    seen_user = False
    for msg in _iter_message_list(messages):
        role = str(msg.get("role") or msg.get("sender_type") or "").lower()
        if role == "user":
            if seen_user:
                groups.append(current)
            seen_user = True
            current = 0
        elif role == "assistant" and seen_user:
            current += _blocks_turn_estimate(msg)
    if seen_user:
        groups.append(current)
    return groups
