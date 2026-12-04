"""Repeatable DataAgent eval-instance preparation, MCP registration, and QA step runner.

Strictly isolated to the eval container (`dataagent-backend-eval` on :8902 by default).
Refuses to target port :8900 or the shared `dataagent-backend` container.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from decimal import Decimal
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
# Read-only sandbox tools for skill files; modeling reads and writes only via the modeling MCP.
MODELING_SANDBOX_TOOLS = ["read", "ls", "grep"]
# Platform routes that require a DataAgent login; everything else uses Widget identity.
ADMIN_ROUTE_PREFIXES = ("/api/v1/dataagent/", "/api/v1/nl2sql-admin/")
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
    # Admin routes reject Widget identity headers; they need a DataAgent login session.
    admin_username: str = "of-e2e-admin"
    _admin_token: str | None = field(default=None, init=False, repr=False)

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
        headers = {"Content-Type": "application/json"}
        if path.startswith(ADMIN_ROUTE_PREFIXES):
            headers["Authorization"] = f"Bearer {self._admin_session_token()}"
        else:
            headers.update({
                "X-DataAgent-Client": "widget",
                "X-DataAgent-Website-Id": self.website_id,
                "X-DataAgent-User-Id": user_id or self.user_id,
            })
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

    def _admin_session_token(self) -> str:
        """Create or reset a throwaway local admin in the eval container, then log in."""
        if self._admin_token:
            return self._admin_token
        password = secrets.token_urlsafe(24)
        subprocess.run(
            ["docker", "exec", self.container_name, "python", "-m", "core.accounts", "create-user",
             "--username", self.admin_username, "--password", password, "--admin"],
            check=True, capture_output=True, timeout=60,
        )
        req = urllib.request.Request(
            self.base_url + "/api/v1/nl2sql/auth/login",
            data=json.dumps({"username": self.admin_username, "password": password}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            cookie = SimpleCookie()
            for header in resp.headers.get_all("Set-Cookie") or []:
                cookie.load(header)
        token = next((m.value for m in cookie.values() if m.value), "")
        if not token:
            raise RuntimeError("DataAgent admin login returned no session cookie")
        self._admin_token = token
        return token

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
        sandbox_tools: list[str] | None = None,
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
                # None leaves the stored selection as is; [] restores all sandbox tools.
                **({"sandbox_tools": sandbox_tools} if sandbox_tools is not None else {}),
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

    def require_default_model(self, model: str) -> str:
        """Return the provider ID only if model is the eval instance's active default."""
        settings = self.request("/api/v1/nl2sql-admin/settings")
        provider_id = settings.get("provider_id")
        for provider in settings.get("providers") or []:
            if (
                provider.get("provider_id") == provider_id
                and provider.get("enabled")
                and (provider.get("enabled_models") or [])[:1] == [model]
                and settings.get("model") == model
            ):
                return str(provider_id)
        raise ValueError(f"Set the DataAgent eval default provider and its first enabled model to use {model!r}")

    def run_qa_question(
        self,
        *,
        qa_agent_id: str,
        question: str,
        timeout_seconds: int = 600,
        model_selection: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """Create a fresh QA topic, ask one question, wait for completion, and return transcript."""
        started = time.monotonic()
        topic = self.request(
            "/api/v1/nl2sql/topics",
            method="POST",
            body={"title": "fullflow-e2e-qa", "agent_id": qa_agent_id},
        )
        topic_id = str(topic.get("topic_id") or topic.get("id"))
        provider_id, model = model_selection or self.pick_deepseek_provider()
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


_QA_TOTAL_LABEL = r"(?:星帆西湖店\s*(?:的\s*)?)?有效订单总额"
_QA_JOINED_BOLD_TOTAL_RE = re.compile(
    rf"(?<=[。！？.!?])[ \t]*(?=\*\*{_QA_TOTAL_LABEL})"
)
_QA_TOTAL_RE = re.compile(
    r"(?:^[ \t]*(?:[>\-][ \t]*)*|(?<!#)#{1,6}[ \t]+)"
    rf"{_QA_TOTAL_LABEL}\s*"
    r"(?:[:：=]|为|是)\s*[¥￥]?([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*元(?![角分])"
    r"(?!\s*[零〇一二两三四五六七八九十\d]+\s*[角分])",
    re.MULTILINE,
)
_SUCCESS_TASK_STATUSES = frozenset({"finished", "completed", "succeeded", "success"})


def _normalize_tool_name(raw_name: str) -> str:
    """Strip optional MCP server prefixes like `mcp__server__tool` -> `tool`."""
    name = raw_name.strip()
    if "__" in name:
        return name.rsplit("__", 1)[-1]
    return name


def _extract_output_text(output: Any) -> str:
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        parts: list[str] = []
        for item in output:
            if isinstance(item, dict):
                txt = item.get("text") or item.get("content")
                if isinstance(txt, str):
                    parts.append(txt)
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if isinstance(output, dict):
        if isinstance(output.get("text"), str):
            return output["text"]
        return json.dumps(output, ensure_ascii=False)
    return str(output)


def _try_parse_json(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    if stripped[0] in "{[":
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            return None
    return None


def extract_tool_calls(messages: Any) -> list[dict[str, Any]]:
    """Extract normalized tool call records from DataAgent topic messages."""
    calls: list[dict[str, Any]] = []
    for msg in _iter_message_list(messages):
        blocks = msg.get("blocks") or msg.get("content_blocks")
        if not isinstance(blocks, list):
            continue
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or blk.get("block_type") or "").lower()
            if btype not in {"tool_use", "tool_call", "mcp_tool_use"}:
                continue
            raw_name = str(blk.get("tool_name") or blk.get("name") or "")
            tool_name = _normalize_tool_name(raw_name)
            output_text = _extract_output_text(blk.get("output") if "output" in blk else blk.get("result"))
            output_json = _try_parse_json(output_text)
            is_error = bool(blk.get("is_error") or blk.get("isError"))
            if not is_error and "MCP_TOOL_ERROR" in output_text:
                is_error = True
            if not is_error and isinstance(output_json, dict) and output_json.get("kind") == "query_error":
                is_error = True
            calls.append(
                {
                    "tool_name": tool_name,
                    "is_error": is_error,
                    "output_json": output_json,
                }
            )
    return calls


def verify_read_material_called(
    messages: Any,
    *,
    expected_material_id: str,
) -> dict[str, Any]:
    """Verify that read_material returned content for the uploaded file."""
    calls = [c for c in extract_tool_calls(messages) if c["tool_name"] == "read_material"]
    succeeded = [
        payload
        for call in calls
        if not call["is_error"]
        and isinstance(payload := call["output_json"], dict)
        and payload.get("mode") == "lines"
        and isinstance(payload.get("material"), dict)
        and payload["material"].get("id") == expected_material_id
        and payload.get("content")
    ]
    return {
        "ok": bool(succeeded),
        "total_calls": len(calls),
        "successful_calls": len(succeeded),
        "line_ranges": [[p.get("line_start"), p.get("line_end")] for p in succeeded],
    }


def verify_exact_qa_amount(answer_text: str, expected: Decimal | int | str) -> dict[str, Any]:
    """Parse the reported total on the requested result line as a decimal."""
    target = Decimal(str(expected))
    # DataAgent can concatenate a tool preamble and a bold answer without a newline.
    separated = _QA_JOINED_BOLD_TOTAL_RE.sub("\n", answer_text)
    plain = separated.translate(str.maketrans("", "", "*`")).replace("−", "-")
    totals = [Decimal(value.replace(",", "")) for value in _QA_TOTAL_RE.findall(plain)]
    return {
        "matched": bool(totals) and all(total == target for total in totals),
        "expected": str(target),
        "reported_totals": [str(total) for total in totals],
    }


def verify_qa_transcript(
    *,
    qa_res: dict[str, Any],
    expected_amount: Decimal | int | str,
    expected_version_id: str,
    expected_version_number: int,
    expected_entity_identifier: str,
    doris_query_log_count: int,
) -> dict[str, Any]:
    """Run strict end-to-end assertions on Step 7 QA result and tool transcript."""
    status = str(qa_res.get("status") or "")
    task_succeeded = status.lower() in _SUCCESS_TASK_STATUSES

    calls = extract_tool_calls(qa_res.get("messages"))
    ontology_reads = [
        c["output_json"]
        for c in calls
        if c["tool_name"] in QA_EXPECTED_TOOLS
        and not c["is_error"]
        and isinstance(c["output_json"], dict)
    ]
    observed_versions = {(p.get("version_id"), p.get("version_number")) for p in ontology_reads}
    version_matched = observed_versions == {(expected_version_id, expected_version_number)}

    resolve_calls = [c for c in calls if c["tool_name"] == "resolve_entity"]
    resolve_errors = [c for c in resolve_calls if c["is_error"]]
    resolve_matched_calls: list[dict[str, Any]] = []
    for c in resolve_calls:
        if c["is_error"] or not isinstance(c["output_json"], dict):
            continue
        payload = c["output_json"]
        if str(payload.get("status") or "").upper() != "MATCHED":
            continue
        candidates = payload.get("candidates") or []
        if any(
            expected_entity_identifier in cand["identifiers"].values()
            for cand in candidates
            if isinstance(cand, dict) and isinstance(cand.get("identifiers"), dict)
        ):
            resolve_matched_calls.append(c)
    resolve_entity_succeeded = bool(resolve_matched_calls)

    doris_calls = [c for c in calls if c["tool_name"] == "odw_query_readonly"]
    successful_doris_calls = [
        c
        for c in doris_calls
        if not c["is_error"]
        and isinstance(c["output_json"], dict)
        and c["output_json"].get("kind") == "query_result"
    ]
    doris_query_succeeded = doris_query_log_count >= 1 and len(successful_doris_calls) >= 1

    amount_check = verify_exact_qa_amount(qa_res.get("answer_text") or "", expected_amount)
    exact_amount_matched = bool(amount_check["matched"])

    all_passed = (
        task_succeeded
        and version_matched
        and resolve_entity_succeeded
        and doris_query_succeeded
        and exact_amount_matched
    )
    return {
        "passed": all_passed,
        "task_succeeded": task_succeeded,
        "task_status": status,
        "version_matched": version_matched,
        "expected_version_id": expected_version_id,
        "expected_version_number": expected_version_number,
        "observed_version_ids": sorted({str(vid) for vid, _ in observed_versions}),
        "observed_version_numbers": sorted({str(num) for _, num in observed_versions}),
        "resolve_entity_succeeded": resolve_entity_succeeded,
        "resolve_entity_calls": len(resolve_calls),
        "resolve_entity_matched": len(resolve_matched_calls),
        "resolve_entity_errors": len(resolve_errors),
        "doris_query_succeeded": doris_query_succeeded,
        "doris_query_log_count": doris_query_log_count,
        "doris_tool_success_count": len(successful_doris_calls),
        "exact_amount_matched": exact_amount_matched,
        "amount_check": amount_check,
    }
