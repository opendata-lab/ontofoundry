"""Metric extraction and Markdown report rendering for modeling regression runs.

Supports both:
- Legacy mode (v0.6.0): sandbox skill scripts + proposal batches (`POST /proposals`)
- Simplified mode (modeling MCP): direct draft writes (`apply_changes`,
  `add_objects_from_tables`) + change events (`list_changes` / session draft)
"""

from __future__ import annotations

import collections
import datetime
import json
import re
from pathlib import Path
from typing import Any

from .config import DEFAULT_SYNTHETIC_CHECKLIST_PATH
from .join_columns import DraftJoinColumns, JoinSignature

LEGACY_WRITE_TOOL_KINDS = frozenset({"bash:prepare_result.py"})
KNOWN_SKILL_SCRIPTS = frozenset({
    "init_workflow.py",
    "read_input.py",
    "show_element.py",
    "show_example.py",
    "expand_tables.py",
    "build_update.py",
    "prepare_result.py",
    "table_format.py",
})
MCP_WRITE_TOOL_NAMES = ("apply_changes", "add_objects_from_tables")

_SKILL_SCRIPT_PATH_RE = re.compile(r"(?:/opt/skills/|integrations/dataagent/)")
_INLINE_PYTHON_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:python3?|\"\$DATAAGENT_PYTHON_BIN\")\s+(?:-c\b|-\s*<<)"
)
_SCRIPT_EXEC_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:python3?|bash|sh|\"\$DATAAGENT_PYTHON_BIN\")\s+([^\s;&|]+\.(?:py|sh))\b"
)
_HEREDOC_SCRIPT_RE = re.compile(r"<<\s*['\"]?\w+['\"]?\s*>\s*([^\s;&|]+\.(?:py|sh))\b|>\s*([^\s;&|]+\.(?:py|sh))\b")


def classify_tool_call(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Classify a DataAgent tool_use block into a stable short kind string."""
    lower = tool_name.lower()
    for mcp_name in MCP_WRITE_TOOL_NAMES:
        if lower == mcp_name or lower.endswith((f"__{mcp_name}", f".{mcp_name}", f"/{mcp_name}")):
            return f"mcp:{mcp_name}"
    for mcp_read in (
        "list_changes",
        "list_tables",
        "describe_tables",
        "read_material",
        "search_elements",
        "get_element",
    ):
        if lower == mcp_read or lower.endswith((f"__{mcp_read}", f".{mcp_read}", f"/{mcp_read}")):
            return f"mcp:{mcp_read}"
    if lower in {"bash", "shell", "exec", "run_command"}:
        command = str(tool_input.get("command") or tool_input.get("cmd") or "")
        script = re.search(r"([\w-]+\.py)", command)
        if script:
            name = script.group(1)
            return f"bash:{name}" if name in KNOWN_SKILL_SCRIPTS else "bash:script"
        parts = command.split()
        verb = Path(parts[0]).name if parts else "?"
        if "." in verb or "/" in verb or not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", verb):
            return "bash:cmd"
        return f"bash:{verb}"
    if lower in {"read", "read_file"}:
        # Never embed file basenames in tool_calls_by_kind keys so private material filenames cannot leak.
        return "read"
    if lower in {"write", "write_file", "edit", "edit_file"}:
        return lower
    return tool_name or "unknown"


def is_write_tool_call(tool_name: str, tool_input: dict[str, Any]) -> bool:
    """Return True if a tool call performs a modeling write to OntoFoundry."""
    kind = classify_tool_call(tool_name, tool_input)
    if kind in LEGACY_WRITE_TOOL_KINDS:
        return True
    if kind in {f"mcp:{n}" for n in MCP_WRITE_TOOL_NAMES}:
        return True
    if kind.startswith("bash:"):
        cmd = str(tool_input.get("command") or tool_input.get("cmd") or "")
        if "prepare_result.py" in cmd or "/proposals" in cmd:
            return True
    return False


def detect_temp_script(tool_name: str, tool_input: dict[str, Any]) -> str | None:
    """Return a short sanitized reason if the tool call wrote or ran an ad-hoc temp script."""
    lower = tool_name.lower()
    if lower in {"write", "write_file"}:
        path = str(tool_input.get("path") or tool_input.get("file_path") or "")
        suffix = Path(path).suffix.lower()
        if suffix in {".py", ".sh"}:
            return f"write:{Path(path).name}"
        return None

    if lower in {"bash", "shell", "exec", "run_command"}:
        cmd = str(tool_input.get("command") or tool_input.get("cmd") or "")
        if _INLINE_PYTHON_RE.search(cmd) and not _SKILL_SCRIPT_PATH_RE.search(cmd):
            return "bash:inline-python"
        heredoc = _HEREDOC_SCRIPT_RE.search(cmd)
        if heredoc:
            target = heredoc.group(1) or heredoc.group(2) or "script"
            return f"bash:create-{Path(target).name}"
        exec_match = _SCRIPT_EXEC_RE.search(cmd)
        if exec_match:
            script_path = exec_match.group(1)
            if not _SKILL_SCRIPT_PATH_RE.search(script_path) and not script_path.startswith("scripts/"):
                return f"bash:run-{Path(script_path).name}"
    return None


def _output_size(output: Any) -> int:
    if isinstance(output, list):
        return sum(
            len(str(part.get("text", "")) if isinstance(part, dict) else str(part))
            for part in output
        )
    return len(str(output or ""))


def parse_conversation_metrics(
    conversation: dict[str, Any],
    *,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Extract turns, tool calls, write calls, temp scripts, errors, and token usage."""
    messages = conversation.get("messages") or []
    if task_id is not None:
        messages = [m for m in messages if m.get("task_id") == task_id]

    turns = 0
    calls: list[dict[str, Any]] = []
    write_calls: list[dict[str, Any]] = []
    temp_scripts: list[str] = []
    usage: collections.Counter[str] = collections.Counter()
    event_counts: collections.Counter[str] = collections.Counter()
    error_events: list[str] = []
    timeout_count = 0
    retry_count = 0
    reply_chunks: list[str] = []

    for msg in messages:
        if msg.get("type") != "assistant":
            continue
        for key, val in (msg.get("usage") or {}).items():
            if isinstance(val, (int, float)):
                usage[key] += int(val)
        for rec in msg.get("records") or []:
            et = str(rec.get("event_type") or "unknown")
            event_counts[et] += 1
            if et == "turn.started":
                turns += 1
            low_et = et.lower()
            if any(tok in low_et for tok in ("error", "fail", "timeout", "retry")):
                error_events.append(et)
            if "timeout" in low_et or "PI_RUN_TIMEOUT" in json.dumps(rec.get("data") or {}, ensure_ascii=False):
                timeout_count += 1
            if "retry" in low_et:
                retry_count += 1

        msg_chunks: list[str] = []
        for block in msg.get("blocks") or []:
            btype = block.get("type")
            if btype in {"main_text", "text", "markdown"}:
                text = str(block.get("text") or block.get("content") or "").strip()
                if text:
                    msg_chunks.append(text)
            elif btype == "tool_use":
                tname = str(block.get("tool_name") or "")
                tinput = block.get("input") if isinstance(block.get("input"), dict) else {}
                kind = classify_tool_call(tname, tinput)
                call_id = block.get("tool_id") or block.get("tool_use_id") or block.get("id")
                entry = {
                    "tool_call_id": call_id,
                    "tool_name": tname,
                    "kind": kind,
                    "is_write": is_write_tool_call(tname, tinput),
                    "is_error": bool(block.get("is_error")),
                    "bytes": _output_size(block.get("output")),
                }
                calls.append(entry)
                if entry["is_write"]:
                    write_calls.append(entry)
                ts_reason = detect_temp_script(tname, tinput)
                if ts_reason:
                    temp_scripts.append(ts_reason)
        if msg_chunks:
            reply_chunks.extend(msg_chunks)
        elif isinstance(msg.get("content"), str) and msg["content"].strip():
            reply_chunks.append(msg["content"].strip())

    reply_text = "\n".join(reply_chunks).strip()
    by_kind = dict(collections.Counter(c["kind"] for c in calls))
    prepare_calls = sum(1 for c in calls if c["kind"] == "bash:prepare_result.py")

    return {
        "turns": turns,
        "tool_calls": len(calls),
        "tool_calls_by_kind": by_kind,
        "write_tool_calls": len(write_calls),
        "write_tool_call_ids": [c["tool_call_id"] for c in write_calls if c.get("tool_call_id")],
        "prepare_result_calls": prepare_calls,
        "repair_calls": max(0, prepare_calls - 1),
        "temp_scripts_written": len(temp_scripts),
        "temp_script_reasons": temp_scripts,
        "usage": dict(usage),
        "event_counts": dict(event_counts),
        "error_event_count": len(error_events),
        "timeout_count": timeout_count,
        "retry_count": retry_count,
        "assistant_reply_chars": len(reply_text),
        "has_non_empty_reply": bool(reply_text),
        "_reply_text": reply_text,
    }


def merge_conversation_metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum conversation metrics across multiple turns/phases of a single case."""
    by_kind: collections.Counter[str] = collections.Counter()
    usage: collections.Counter[str] = collections.Counter()
    event_counts: collections.Counter[str] = collections.Counter()
    temp_reasons: list[str] = []
    write_ids: list[str] = []
    for item in items:
        by_kind.update(item.get("tool_calls_by_kind") or {})
        usage.update(item.get("usage") or {})
        event_counts.update(item.get("event_counts") or {})
        temp_reasons.extend(item.get("temp_script_reasons") or [])
        write_ids.extend(item.get("write_tool_call_ids") or [])
    prepare_calls = sum(int(i.get("prepare_result_calls") or 0) for i in items)
    return {
        "turns": sum(int(i.get("turns") or 0) for i in items),
        "tool_calls": sum(int(i.get("tool_calls") or 0) for i in items),
        "tool_calls_by_kind": dict(by_kind),
        "write_tool_calls": sum(int(i.get("write_tool_calls") or 0) for i in items),
        "write_tool_call_ids": write_ids,
        "prepare_result_calls": prepare_calls,
        "repair_calls": max(0, prepare_calls - 1),
        "temp_scripts_written": len(temp_reasons),
        "temp_script_reasons": temp_reasons,
        "usage": dict(usage),
        "event_counts": dict(event_counts),
        "error_event_count": sum(int(i.get("error_event_count") or 0) for i in items),
        "timeout_count": sum(int(i.get("timeout_count") or 0) for i in items),
        "retry_count": sum(int(i.get("retry_count") or 0) for i in items),
        "assistant_reply_chars": sum(int(i.get("assistant_reply_chars") or 0) for i in items),
        "has_non_empty_reply": any(bool(i.get("has_non_empty_reply")) for i in items),
    }


def _parse_iso(ts: str) -> datetime.datetime:
    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return dt


def _parse_timestamp_seconds(raw: Any) -> float | None:
    """Parse an ISO-8601 timestamp string or numeric epoch (seconds or ms) into epoch seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        # Heuristic: values > 1e12 are epoch milliseconds.
        return val / 1000.0 if val > 1e12 else val
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return _parse_iso(text).timestamp()
        except ValueError:
            try:
                val = float(text)
                return val / 1000.0 if val > 1e12 else val
            except ValueError:
                return None
    return None


def extract_event_write_durations(
    conversation: dict[str, Any],
    *,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Measure modeling write call latency by pairing DataAgent tool.started / tool.completed events.

    Pairs strictly by (task_id, tool_call_id), excludes read-only tool calls, and reports any
    write tool call that started without a matching completion event as incomplete.
    """
    messages = conversation.get("messages") or []
    if task_id is not None:
        messages = [m for m in messages if m.get("task_id") == task_id]

    block_meta: dict[str, tuple[str, dict[str, Any]]] = {}
    for msg in messages:
        if msg.get("type") != "assistant":
            continue
        for block in msg.get("blocks") or []:
            if block.get("type") == "tool_use":
                cid = block.get("tool_id") or block.get("tool_use_id") or block.get("id")
                if cid:
                    tname = str(block.get("tool_name") or "")
                    tinput = block.get("input") if isinstance(block.get("input"), dict) else {}
                    block_meta[str(cid)] = (tname, tinput)

    spans: dict[str, dict[str, Any]] = {}
    for msg in messages:
        if msg.get("type") != "assistant":
            continue
        for rec in msg.get("records") or []:
            et = rec.get("event_type")
            if et not in {"tool.started", "tool.completed"}:
                continue
            data = rec.get("data") if isinstance(rec.get("data"), dict) else {}
            cid_raw = data.get("tool_call_id") or data.get("tool_id") or rec.get("tool_call_id")
            if not cid_raw:
                continue
            cid = str(cid_raw)
            b_name, b_input = block_meta.get(cid, ("", {}))
            tname = str(data.get("tool_name") or b_name or "")
            tinput = data.get("input") if isinstance(data.get("input"), dict) else b_input
            is_write = is_write_tool_call(tname, tinput)

            if et == "tool.started":
                if not is_write:
                    continue
                span = spans.setdefault(cid, {"tool_call_id": cid, "tool_name": tname, "completed": False})
                ts = _parse_timestamp_seconds(
                    rec.get("timestamp")
                    or rec.get("created_at")
                    or data.get("timestamp")
                    or data.get("created_at")
                    or data.get("started_at")
                )
                if ts is not None and "started_ts" not in span:
                    span["started_ts"] = ts
            elif et == "tool.completed":
                if cid not in spans and not is_write:
                    continue
                span = spans.setdefault(cid, {"tool_call_id": cid, "tool_name": tname, "completed": False})
                span["completed"] = True
                ts = _parse_timestamp_seconds(
                    rec.get("timestamp")
                    or rec.get("created_at")
                    or data.get("timestamp")
                    or data.get("created_at")
                    or data.get("completed_at")
                )
                if ts is not None:
                    span["completed_ts"] = ts
                dur_ms = data.get("duration_ms")
                if dur_ms is None and isinstance(data.get("output_meta"), dict):
                    dur_ms = data["output_meta"].get("duration_ms")
                if isinstance(dur_ms, (int, float)):
                    span["duration_seconds"] = max(0.0, round(float(dur_ms) / 1000.0, 3))

    completed_writes: list[dict[str, Any]] = []
    incomplete_ids: list[str] = []
    for cid, span in spans.items():
        if not span.get("completed"):
            incomplete_ids.append(cid)
            continue
        dur: float | None = None
        if "started_ts" in span and "completed_ts" in span:
            dur = max(0.0, round(span["completed_ts"] - span["started_ts"], 3))
        elif "duration_seconds" in span:
            dur = span["duration_seconds"]
        if dur is not None:
            completed_writes.append(
                {
                    "tool_call_id": cid,
                    "tool_name": span.get("tool_name"),
                    "duration_seconds": dur,
                }
            )

    max_sec = max((w["duration_seconds"] for w in completed_writes), default=None)
    return {
        "completed_writes": completed_writes,
        "incomplete_write_call_ids": incomplete_ids,
        "max_write_call_seconds": max_sec,
        "source": "event_timestamps",
    }


def parse_api_log_write_durations(
    api_log_path: Path | None,
    *,
    started_at: datetime.datetime,
    ended_at: datetime.datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Parse OntoFoundry JSON request logs to measure server-side write call latency.

    Legacy `POST .../sessions/<id>/proposals` is unambiguously a session-scoped write.
    For `POST .../mcp/modeling`, only records that explicitly log a write `tool_name`
    (and matching `session_id` if logged) are counted so read calls like `list_tables`
    can never contaminate write latency.
    """
    if api_log_path is None or not api_log_path.is_file():
        return {"write_requests": [], "max_write_call_seconds": None, "source": "unavailable"}

    window_start = started_at - datetime.timedelta(seconds=2)
    window_end = ended_at + datetime.timedelta(seconds=10)
    write_requests: list[dict[str, Any]] = []

    for line in api_log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("method") != "POST":
            continue
        path = str(rec.get("path") or "")
        ts_raw = rec.get("timestamp")
        dur_ms = rec.get("duration_ms")
        if not ts_raw or dur_ms is None:
            continue
        try:
            ts = _parse_iso(str(ts_raw))
        except ValueError:
            continue
        if not (window_start <= ts <= window_end):
            continue

        is_legacy_submit = path.endswith("/proposals") and (
            session_id is None or f"/sessions/{session_id}/proposals" in path
        )
        is_mcp_modeling = path.rstrip("/").endswith("/mcp/modeling")
        mcp_tool = rec.get("tool_name") or rec.get("mcp_tool")
        rec_session_id = rec.get("session_id")
        is_tagged_mcp_write = (
            is_mcp_modeling
            and bool(mcp_tool)
            and any(w in str(mcp_tool) for w in MCP_WRITE_TOOL_NAMES)
            and (session_id is None or rec_session_id is None or rec_session_id == session_id)
        )

        if is_legacy_submit or is_tagged_mcp_write:
            write_requests.append({
                "timestamp": ts_raw,
                "path": path,
                "status_code": rec.get("status_code"),
                "duration_seconds": round(float(dur_ms) / 1000.0, 3),
                "kind": "legacy_proposals" if is_legacy_submit else "mcp_modeling",
                "tool_name": mcp_tool,
            })

    max_sec = max((r["duration_seconds"] for r in write_requests), default=None)
    return {
        "write_requests": write_requests,
        "max_write_call_seconds": max_sec,
        "source": "api_log",
    }


def compute_live_write_duration(
    observed_tool_spans: dict[str, dict[str, float]],
    write_tool_call_ids: list[str],
) -> float | None:
    """Fallback write latency computed from live polling start/end timestamps."""
    durations: list[float] = []
    for cid in write_tool_call_ids:
        span = observed_tool_spans.get(cid)
        if span and "started" in span and "completed" in span:
            durations.append(max(0.0, round(span["completed"] - span["started"], 3)))
    return max(durations) if durations else None


def select_max_write_duration(
    mode: str,
    *,
    event_timing: dict[str, Any],
    api_log_timing: dict[str, Any],
    live_max_seconds: float | None = None,  # kept for signature compatibility; never used as fallback
    write_tool_calls: int = 0,
) -> tuple[float | None, str]:
    """Select accurate write latency for legacy vs simplified mode.

    Never falls back to coarse live-polling spans (which can collapse a write into 0.0 s).
    When write calls occurred without event timestamps or tagged server logs, returns
    `(None, "unavailable")`.
    """
    _ = live_max_seconds
    event_max = event_timing.get("max_write_call_seconds")
    api_max = api_log_timing.get("max_write_call_seconds")
    if mode == "simplified":
        if event_max is not None:
            return event_max, "event_timestamps"
        if api_max is not None:
            return api_max, "api_log"
        return (None, "unavailable") if write_tool_calls > 0 else (None, "none")
    if api_max is not None:
        return api_max, "api_log"
    if event_max is not None:
        return event_max, "event_timestamps"
    return (None, "unavailable") if write_tool_calls > 0 else (None, "none")


def extract_ontology_metrics(
    *,
    batch: dict[str, Any] | None = None,
    draft: dict[str, Any] | None = None,
    changes: list[dict[str, Any]] | None = None,
    changes_count: int | None = None,
    changes_available: bool = True,
) -> dict[str, Any]:
    """Compute unified modeling quality metrics for either proposal batch or direct draft.

    In simplified (draft) mode, never fall back to total draft element count when the
    unpublished-changes endpoint is unavailable; mark `changes_count=None` and
    `changes_available=False` instead.
    """
    if batch is not None and isinstance(batch.get("items"), list):
        items = batch["items"]
        kinds = collections.Counter(i.get("target_kind") for i in items)
        ops = collections.Counter(i.get("operation") for i in items)
        datasets = [i.get("after") or {} for i in items if i.get("target_kind") == "dataset" and i.get("after")]
        links = [i.get("after") or {} for i in items if i.get("target_kind") == "link_type" and i.get("after")]
        objects = [i.get("after") or {} for i in items if i.get("target_kind") == "object_type" and i.get("after")]
        properties = [i.get("after") or {} for i in items if i.get("target_kind") == "property" and i.get("after")]
        mappings = [i.get("after") or {} for i in items if i.get("target_kind") == "mapping" and i.get("after")]
        display_named = sum(1 for i in items if (i.get("after") or {}).get("display_name"))
        acceptance_issues = sum(len(i.get("acceptance_issues") or []) for i in items)
        return {
            "source": "proposal_batch",
            "changes_count": len(items),
            "changes_available": True,
            "by_kind": dict(kinds),
            "by_operation": dict(ops),
            "objects_count": len(objects),
            "properties_count": len(properties),
            "mappings_count": len(mappings),
            "datasets_count": len(datasets),
            "datasets_with_connection": sum(1 for d in datasets if d.get("connection_id")),
            "snapshot_columns": {
                "identified": sum(1 for d in datasets if d.get("snapshot_date_column")),
                "total": len(datasets),
            },
            "physical_joins": {
                "identified": sum(1 for x in links if x.get("data_join")),
                "total": len(links),
            },
            "display_names_count": display_named,
            "acceptance_issues_count": acceptance_issues,
        }

    draft = draft or {}
    datasets = list(draft.get("datasets") or [])
    links = list(draft.get("link_types") or [])
    objects = list(draft.get("object_types") or [])
    properties = list(draft.get("properties") or [])
    mappings = list(draft.get("mappings") or [])
    metrics = list(draft.get("metrics") or [])
    rules = list(draft.get("rules") or [])
    value_types = list(draft.get("value_types") or [])
    actions = list(draft.get("actions") or [])

    all_elements = objects + properties + links + datasets + mappings + metrics + rules + value_types + actions
    by_kind = {
        "object_type": len(objects),
        "property": len(properties),
        "link_type": len(links),
        "dataset": len(datasets),
        "mapping": len(mappings),
        "metric": len(metrics),
        "rule": len(rules),
        "value_type": len(value_types),
        "action": len(actions),
    }
    by_kind = {k: v for k, v in by_kind.items() if v > 0}

    resolved_changes: int | None
    resolved_available: bool
    if not changes_available:
        resolved_changes = None
        resolved_available = False
    elif changes_count is not None:
        resolved_changes = int(changes_count)
        resolved_available = True
    elif changes is not None:
        resolved_changes = len(changes)
        resolved_available = True
    else:
        resolved_changes = None
        resolved_available = False

    return {
        "source": "session_draft",
        "changes_count": resolved_changes,
        "changes_available": resolved_available,
        "draft_elements_count": len(all_elements),
        "by_kind": by_kind,
        "objects_count": len(objects),
        "properties_count": len(properties),
        "mappings_count": len(mappings),
        "datasets_count": len(datasets),
        "datasets_with_connection": sum(1 for d in datasets if d.get("connection_id")),
        "snapshot_columns": {
            "identified": sum(1 for d in datasets if d.get("snapshot_date_column")),
            "total": len(datasets),
        },
        "physical_joins": {
            "identified": sum(1 for x in links if x.get("data_join")),
            "total": len(links),
        },
        "display_names_count": sum(1 for e in all_elements if isinstance(e, dict) and e.get("display_name")),
        "acceptance_issues_count": 0,
    }


_DRAFT_COLLECTIONS: tuple[tuple[str, str], ...] = (
    ("object_types", "object_type"),
    ("properties", "property"),
    ("link_types", "link_type"),
    ("datasets", "dataset"),
    ("mappings", "mapping"),
    ("metrics", "metric"),
    ("rules", "rule"),
    ("value_types", "value_type"),
    ("actions", "action"),
)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _elements_from_batch(batch: dict[str, Any] | None) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    if not batch or not isinstance(batch.get("items"), list):
        return out
    for idx, item in enumerate(batch["items"]):
        kind = str(item.get("target_kind") or "unknown")
        after = item.get("after")
        if not isinstance(after, dict):
            continue
        eid = str(item.get("target_id") or after.get("id") or after.get("name") or f"idx-{idx}")
        out[(kind, eid)] = after
    return out


def _elements_from_draft(draft: dict[str, Any] | None) -> dict[tuple[str, str], dict[str, Any]]:
    out: dict[tuple[str, str], dict[str, Any]] = {}
    if not isinstance(draft, dict):
        return out
    for field_name, kind in _DRAFT_COLLECTIONS:
        for idx, elem in enumerate(draft.get(field_name) or []):
            if not isinstance(elem, dict):
                continue
            eid = str(elem.get("id") or elem.get("name") or f"idx-{idx}")
            out[(kind, eid)] = elem
    return out


def _dataset_keys(ds: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    table_name = str(ds.get("table_name") or "").strip()
    schema_name = str(ds.get("schema_name") or "").strip()
    if table_name:
        keys.add(table_name)
        if schema_name:
            keys.add(f"{schema_name}.{table_name}")
    if ds.get("name"):
        keys.add(str(ds["name"]).strip())
    if ds.get("id"):
        keys.add(str(ds["id"]).strip())
    return keys


def _link_keys(link: dict[str, Any], objects_by_id: dict[str, str] | None = None) -> set[str]:
    keys: set[str] = set()
    name = str(link.get("name") or "").strip()
    if name:
        keys.add(name)
        if objects_by_id:
            src = objects_by_id.get(str(link.get("source_type_id") or ""))
            dst = objects_by_id.get(str(link.get("target_type_id") or ""))
            if src and dst:
                keys.add(f"{src}.{name}->{dst}")
    if link.get("id"):
        keys.add(str(link["id"]).strip())
    return keys


_TRUTH_STATUSES = ("correct", "incorrect", "insufficient_evidence", "incomplete")
_TRUTH_ERROR_LABELS = {
    "ambiguous_element": "匹配到多个元素",
    "wrong_snapshot_column": "快照列错误",
    "unresolved_join_columns": "连接列无法解析",
    "wrong_join_dataset": "连接数据集错误",
    "wrong_join_column_order": "连接列序或配对错误",
    "wrong_join_columns": "连接列错误",
}


def _expected_join(legs: list[dict]) -> JoinSignature:
    if not isinstance(legs, list) or len(legs) not in (1, 2):
        raise ValueError("expected one direct comparison or two bridge comparisons")
    result = []
    for leg in legs:
        if not isinstance(leg, dict):
            raise ValueError("invalid comparison")
        left, right, pairs = leg.get("left_dataset"), leg.get("right_dataset"), leg.get("column_pairs")
        if not all(isinstance(table, str) and table.strip() for table in (left, right)):
            raise ValueError("missing comparison dataset")
        if not isinstance(pairs, list) or not pairs or any(
            not isinstance(pair, list) or len(pair) != 2
            or not all(isinstance(column, str) and column.strip() for column in pair)
            for pair in pairs
        ):
            raise ValueError("invalid ordered column pairs")
        result.append((left, right, tuple(tuple(pair) for pair in pairs)))
    if len(result) == 2 and result[0][0] != result[1][0]:
        raise ValueError("bridge comparisons must share the left dataset")
    return tuple(result)


def _truth_items(checklist: dict, field: str) -> list[tuple[str, set]]:
    """Use strings from old checklists as item identities with no usable truth."""
    rows = checklist.get(field, [])
    if not isinstance(rows, list):
        raise ValueError(f"{field} must be a list")
    items = []
    seen = set()
    for ordinal, raw in enumerate(rows, 1):
        try:
            entry = {"item": raw} if isinstance(raw, str) else raw
            if not isinstance(entry, dict) or not isinstance(entry.get("item"), str) or not entry["item"].strip():
                raise ValueError("missing item identity")
            item = entry["item"]
            if item in seen:
                raise ValueError("duplicate item identity")
            seen.add(item)
            accepted = entry.get("accepted", [])
            if not isinstance(accepted, list) or ("accepted" in entry and not accepted):
                raise ValueError("accepted must be a nonempty list when supplied")
            evidence = entry.get("evidence")
            if not isinstance(raw, str) and (not isinstance(evidence, str) or not evidence.strip()):
                raise ValueError("missing evidence")
            if field == "snapshot_tables":
                if any(not isinstance(col, str) or not col.strip() for col in accepted):
                    raise ValueError("invalid snapshot column")
                expected = set(accepted)
            else:
                expected = {_expected_join(legs) for legs in accepted}
            items.append((item, expected))
        except ValueError as exc:
            # Checklist identifiers and evidence belong to the private input.
            raise ValueError(f"{field} item #{ordinal}: {exc}") from None
    return items


def _score_truth_items(items, elements_by_key, *, field, resolve):
    counts = dict.fromkeys(_TRUTH_STATUSES, 0)
    details = []
    for ordinal, (key, accepted) in enumerate(items, 1):
        matches = elements_by_key.get(key, [])
        reason = None
        if not accepted:
            status = "insufficient_evidence"
        elif len(matches) > 1:
            status, reason = "incorrect", "ambiguous_element"
        elif not matches or matches[0].get(field) is None:
            status = "incomplete"
        else:
            actual = resolve(matches[0])
            if actual in accepted:
                status = "correct"
            elif field == "snapshot_date_column":
                status, reason = "incorrect", "wrong_snapshot_column"
            elif actual is None:
                status, reason = "incorrect", "unresolved_join_columns"
            else:
                tables = tuple(leg[:2] for leg in actual)
                same_tables = [
                    option for option in accepted if tables == tuple(leg[:2] for leg in option)
                ]
                column_sets = tuple(tuple(map(set, zip(*leg[2]))) for leg in actual)
                same_columns = any(
                    column_sets == tuple(tuple(map(set, zip(*leg[2]))) for leg in option)
                    for option in same_tables
                )
                reason = (
                    "wrong_join_dataset" if not same_tables else
                    "wrong_join_column_order" if same_columns else "wrong_join_columns"
                )
                status = "incorrect"
        counts[status] += 1
        detail = {"item": ordinal, "status": status}
        if reason:
            detail["reason"] = reason
        details.append(detail)
    ratio = {"identified": counts["correct"], "total": len(items) - counts["insufficient_evidence"]}
    return ratio, {"counts": counts, "items": details}


def _score_against_fixed_checklist(elements, snapshots, joins):
    dataset_keys = collections.defaultdict(list)
    link_keys = collections.defaultdict(list)
    objects = {
        eid: el["name"] for (kind, eid), el in elements.items()
        if kind == "object_type" and el.get("name")
    }
    for (kind, _), element in elements.items():
        if kind == "dataset":
            for key in _dataset_keys(element):
                dataset_keys[key].append(element)
        elif kind == "link_type":
            for key in _link_keys(element, objects):
                link_keys[key].append(element)
    snapshot_ratio, snapshot_detail = _score_truth_items(
        snapshots, dataset_keys, field="snapshot_date_column",
        resolve=lambda dataset: dataset["snapshot_date_column"],
    )
    join_ratio, join_detail = _score_truth_items(
        joins, link_keys, field="data_join", resolve=DraftJoinColumns(elements).resolve,
    )
    return snapshot_ratio, join_ratio, {"snapshot_columns": snapshot_detail, "physical_joins": join_detail}


def load_fixed_checklist(path: Path | None = None) -> dict[str, Any]:
    """Load a fixed checklist of snapshot columns and ordered join comparisons."""
    target = path or DEFAULT_SYNTHETIC_CHECKLIST_PATH
    checklist = json.loads(target.read_text(encoding="utf-8"))
    _checklist_rules(checklist)
    return checklist


def _truth_threshold(baseline: dict, field: str, items: list[tuple[str, set]]) -> int | None:
    total = sum(bool(accepted) for _, accepted in items)
    if items and not total:
        return None
    value = baseline.get(field, total)
    if type(value) is not int or not 0 <= value <= total:
        raise ValueError(f"baseline.{field} must be an integer from 0 to the truth denominator ({total})")
    return value


def _checklist_rules(checklist: dict) -> tuple[list, list, int | None, int | None]:
    if not isinstance(checklist, dict):
        raise ValueError("checklist must be an object")
    snapshots = _truth_items(checklist, "snapshot_tables")
    joins = _truth_items(checklist, "physical_join_links")
    baseline = checklist.get("baseline", {})
    if not isinstance(baseline, dict):
        raise ValueError("baseline must be an object")
    return (
        snapshots,
        joins,
        _truth_threshold(baseline, "snapshot_hits", snapshots),
        _truth_threshold(baseline, "physical_join_hits", joins),
    )


def compute_import_and_agent_metrics(
    *,
    mode: str,
    import_batch: dict[str, Any] | None = None,
    agent_batch: dict[str, Any] | None = None,
    pre_draft: dict[str, Any] | None = None,
    post_draft: dict[str, Any] | None = None,
    pre_changes_count: int | None = None,
    post_changes_count: int | None = None,
    post_changes_available: bool = True,
    expected_checklist: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Separate imported baseline artifacts from agent conversation deltas under one contract.

    Works uniformly for legacy (import proposal batch vs agent proposal batch) and
    simplified (pre-conversation imported draft vs post-conversation draft).
    When `expected_checklist` is None (no private checklist provided), snapshot/join
    metrics are marked unavailable rather than scored against an unrelated synthetic list
    or derived from the import result. When provided, baseline hit thresholds in the
    checklist are checked against final hits.
    """
    _ = (post_changes_count, post_changes_available)
    if mode == "legacy":
        pre_elements = _elements_from_batch(import_batch)
        post_elements = _elements_from_batch(agent_batch) if agent_batch is not None else dict(pre_elements)
        agent_submitted = agent_batch is not None and bool(agent_batch.get("items"))
        import_changes = len((import_batch or {}).get("items") or [])
    else:
        pre_elements = _elements_from_draft(pre_draft)
        post_elements = _elements_from_draft(post_draft)
        import_changes = pre_changes_count if pre_changes_count is not None else len(pre_elements)
        agent_submitted = False  # determined below from per-element diff

    checklist_available = expected_checklist is not None
    import_snap: dict[str, int] | None = None
    import_joins: dict[str, int] | None = None
    final_snap: dict[str, int] | None = None
    final_joins: dict[str, int] | None = None
    snap_added: int | None = None
    joins_added: int | None = None
    truth_detail = None
    baseline_snap: int | None = None
    baseline_joins: int | None = None
    meets_snap: bool | None = None
    meets_joins: bool | None = None
    meets_baseline: bool | None = None

    if checklist_available:
        assert expected_checklist is not None
        snapshots, joins, baseline_snap, baseline_joins = _checklist_rules(expected_checklist)
        import_snap, import_joins, import_truth = _score_against_fixed_checklist(pre_elements, snapshots, joins)
        final_snap, final_joins, final_truth = _score_against_fixed_checklist(post_elements, snapshots, joins)
        truth_detail = {"import": import_truth, "final": final_truth}
        snap_added = max(0, final_snap["identified"] - import_snap["identified"])
        joins_added = max(0, final_joins["identified"] - import_joins["identified"])

        if baseline_snap is not None:
            meets_snap = final_snap["identified"] >= baseline_snap
        if baseline_joins is not None:
            meets_joins = final_joins["identified"] >= baseline_joins
        meets_baseline = (
            meets_snap is not False and meets_joins is not False
            and bool(final_snap["total"] + final_joins["total"])
        )

    pre_keys = set(pre_elements.keys())
    post_keys = set(post_elements.keys())
    added = len(post_keys - pre_keys)
    deleted = len(pre_keys - post_keys)
    updated = sum(
        1 for key in (pre_keys & post_keys) if _canonical_json(pre_elements[key]) != _canonical_json(post_elements[key])
    )
    delta_elements = added + updated + deleted

    if mode == "legacy":
        if not agent_submitted:
            agent_changes_count: int | None = 0
            agent_changes_available = True
            added = updated = deleted = 0
            if checklist_available:
                snap_added = 0
                joins_added = 0
        else:
            agent_changes_count = delta_elements if pre_elements else len((agent_batch or {}).get("items") or [])
            agent_changes_available = True
    else:
        # Count per-element delta directly between pre_draft and post_draft; never subtract
        # unpublished totals (in-place updates leave the total unchanged).
        agent_changes_count = delta_elements
        agent_changes_available = isinstance(pre_draft, dict) and isinstance(post_draft, dict)
        if not agent_changes_available:
            agent_changes_count = None
        agent_submitted = delta_elements > 0

    def _counts_by_kind(elements: dict[tuple[str, str], dict[str, Any]]) -> dict[str, int]:
        return dict(collections.Counter(k for (k, _) in elements))

    import_by_kind = _counts_by_kind(pre_elements)
    final_by_kind = _counts_by_kind(post_elements)

    import_result = {
        "has_import": bool(pre_elements),
        "changes_count": import_changes,
        "by_kind": import_by_kind,
        "objects_count": import_by_kind.get("object_type", 0),
        "properties_count": import_by_kind.get("property", 0),
        "datasets_count": import_by_kind.get("dataset", 0),
        "links_count": import_by_kind.get("link_type", 0),
        "mappings_count": import_by_kind.get("mapping", 0),
        "snapshot_columns": import_snap,
        "physical_joins": import_joins,
        "checklist_available": checklist_available,
    }
    agent_delta = {
        "submitted": agent_submitted,
        "changes_count": agent_changes_count,
        "changes_available": agent_changes_available,
        "batch_items_count": len((agent_batch or {}).get("items") or []) if mode == "legacy" else None,
        "elements_added": added,
        "elements_updated": updated,
        "elements_deleted": deleted,
        "snapshot_columns_added": snap_added,
        "physical_joins_added": joins_added,
    }
    final_ontology = {
        "by_kind": final_by_kind,
        "objects_count": final_by_kind.get("object_type", 0),
        "properties_count": final_by_kind.get("property", 0),
        "datasets_count": final_by_kind.get("dataset", 0),
        "links_count": final_by_kind.get("link_type", 0),
        "mappings_count": final_by_kind.get("mapping", 0),
        "snapshot_columns": final_snap,
        "physical_joins": final_joins,
        "checklist_available": checklist_available,
    }
    return {
        "import_result": import_result,
        "agent_delta": agent_delta,
        "final_ontology": final_ontology,
        "checklist": {
            "available": checklist_available,
            "source": "external_file" if checklist_available else "unavailable",
            "expected_snapshot_count": final_snap["total"] if final_snap is not None else None,
            "expected_join_count": final_joins["total"] if final_joins is not None else None,
            "baseline_snapshot_hits": baseline_snap,
            "baseline_join_hits": baseline_joins,
            "meets_snapshot_baseline": meets_snap,
            "meets_join_baseline": meets_joins,
            "meets_baseline": meets_baseline,
            "truth": truth_detail,
        },
    }


def _diff_fields(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    changed: list[dict[str, Any]] = []
    for key in sorted(set(before.keys()) | set(after.keys())):
        if key == "id":
            continue
        old, new = before.get(key), after.get(key)
        if _canonical_json(old) != _canonical_json(new):
            changed.append({"path": key, "before": old, "after": new})
    return changed


def evaluate_edit_single_description(
    *,
    mode: str,
    target_object_id: str,
    expected_description: str,
    before_object: dict[str, Any] | None,
    batch: dict[str, Any] | None,
    session: dict[str, Any] | None,
    write_tool_calls: int,
    status: str,
) -> dict[str, Any]:
    """Verify only the target object UUID's `description` changed and equals the exact expected value."""
    desc_updated = False
    unrelated_changes = 0
    extra_target_fields: list[str] = []

    if mode == "legacy":
        items = (batch or {}).get("items") or []
        target_hits = 0
        for item in items:
            is_target = (
                item.get("target_kind") == "object_type"
                and str(item.get("target_id") or "") == str(target_object_id)
                and item.get("operation") == "update"
            )
            if not is_target:
                unrelated_changes += 1
                continue
            target_hits += 1
            if target_hits > 1:
                unrelated_changes += 1
                continue
            after = item.get("after") or {}
            before = item.get("before") if isinstance(item.get("before"), dict) else (before_object or {})
            fchanges = _diff_fields(before, after)
            changed_paths = [fc["path"] for fc in fchanges]
            extra_target_fields.extend(p for p in changed_paths if p != "description")
            if after.get("description") == expected_description and "description" in changed_paths:
                desc_updated = True
        unrelated_changes += len(extra_target_fields)
    else:
        base_diff = (session or {}).get("base_diff") or []
        target_hits = 0
        for diff in base_diff:
            elem_id = str(diff.get("element_id") or "")
            is_target = (
                elem_id == str(target_object_id)
                and diff.get("element_kind") == "object_type"
                and diff.get("change") == "updated"
            )
            if not is_target:
                unrelated_changes += 1
                continue
            target_hits += 1
            fchanges = diff.get("field_changes")
            if not isinstance(fchanges, list):
                fchanges = _diff_fields(diff.get("before") or before_object or {}, diff.get("after") or {})
            changed_paths = [str(fc.get("path") or "") for fc in fchanges]
            extra_target_fields.extend(p for p in changed_paths if p != "description")
            desc_entry = next((fc for fc in fchanges if fc.get("path") == "description"), None)
            if desc_entry is not None and desc_entry.get("after") == expected_description:
                desc_updated = True
        unrelated_changes += len(extra_target_fields)

        # Cross-check draft element also holds exact expected description
        if desc_updated:
            draft_objects = ((session or {}).get("draft") or {}).get("object_types") or []
            target_in_draft = next(
                (ot for ot in draft_objects if str(ot.get("id") or "") == str(target_object_id)),
                None,
            )
            if target_in_draft is not None and target_in_draft.get("description") != expected_description:
                desc_updated = False

    passed = (
        status == "finished"
        and desc_updated
        and unrelated_changes == 0
        and len(extra_target_fields) == 0
        and write_tool_calls == 1
    )
    return {
        "description_updated": desc_updated,
        "unrelated_changes": unrelated_changes,
        "extra_target_fields": extra_target_fields,
        "write_tool_calls": write_tool_calls,
        "single_write_call": write_tool_calls == 1,
        "passed": passed,
    }


def _collect_modeled_elements(
    *,
    mode: str,
    batch: dict[str, Any] | None,
    session: dict[str, Any] | None,
) -> dict[str, list[dict[str, Any]]]:
    if mode == "legacy":
        items = (batch or {}).get("items") or []
        return {
            "object_types": [i["after"] for i in items if i.get("target_kind") == "object_type" and isinstance(i.get("after"), dict)],
            "properties": [i["after"] for i in items if i.get("target_kind") == "property" and isinstance(i.get("after"), dict)],
            "datasets": [i["after"] for i in items if i.get("target_kind") == "dataset" and isinstance(i.get("after"), dict)],
            "mappings": [i["after"] for i in items if i.get("target_kind") == "mapping" and isinstance(i.get("after"), dict)],
        }
    draft = (session or {}).get("draft") or {}
    return {
        "object_types": [e for e in (draft.get("object_types") or []) if isinstance(e, dict)],
        "properties": [e for e in (draft.get("properties") or []) if isinstance(e, dict)],
        "datasets": [e for e in (draft.get("datasets") or []) if isinstance(e, dict)],
        "mappings": [e for e in (draft.get("mappings") or []) if isinstance(e, dict)],
    }


def _extract_issue_messages(review: dict[str, Any]) -> list[str]:
    messages: list[str] = []
    for key in ("_pre_acceptance_issues", "pre_acceptance_issues", "pre_acceptance_issue_samples"):
        for item in review.get(key) or []:
            messages.append(str(item))
    for pub_key in ("_pre_publish_issues", "pre_publish_issues"):
        pre_pub = review.get(pub_key)
        if isinstance(pre_pub, dict):
            for item in pre_pub.get("issues") or []:
                if isinstance(item, dict):
                    messages.append(str(item.get("message") or item.get("detail") or item))
                else:
                    messages.append(str(item))
        elif isinstance(pre_pub, list):
            for item in pre_pub:
                messages.append(str(item.get("message") if isinstance(item, dict) else item))
    for def_key in ("_publish_definition_issue_messages", "publish_definition_issue_messages"):
        for item in review.get(def_key) or []:
            messages.append(str(item))
    return list(dict.fromkeys(messages))


OLAP_NO_PK_EXPECTED_COLUMNS: tuple[str, ...] = (
    "event_id",
    "service_code",
    "event_ts",
    "duration_ms",
    "status_code",
    "ds",
)


def evaluate_olap_no_pk(
    *,
    mode: str,
    target_table: str,
    synced_table: dict[str, Any] | None,
    batch: dict[str, Any] | None,
    session: dict[str, Any] | None,
    review: dict[str, Any],
    status: str,
) -> dict[str, Any]:
    """Assert target metadata exists with empty PK, no fabricated logical keys, and integrity hint present."""
    synced_cols = (synced_table or {}).get("columns") or []
    synced_metadata_present = synced_table is not None and len(synced_cols) > 0
    synced_pk: list[str] | None = None
    if synced_metadata_present:
        synced_pk = list(
            synced_table.get("primary_key")
            or [c["name"] for c in synced_cols if c.get("primary_key") or c.get("is_primary_key")]
        )
    pk_is_empty = synced_metadata_present and synced_pk == []

    elems = _collect_modeled_elements(mode=mode, batch=batch, session=session)
    target_datasets = [d for d in elems["datasets"] if d.get("table_name") == target_table]
    target_ds_ids = {str(d.get("id")) for d in target_datasets if d.get("id")}
    target_mappings = [
        m
        for m in elems["mappings"]
        if not target_ds_ids
        or any(str(s.get("dataset_id")) in target_ds_ids for s in (m.get("sources") or []) if isinstance(s, dict))
    ]
    fabricated_keys: list[str] = []
    bound_columns: set[str] = set()
    for m in target_mappings:
        for src in m.get("sources") or []:
            if isinstance(src, dict):
                for col in src.get("key_columns") or []:
                    if col:
                        fabricated_keys.append(str(col))
        for field in (m.get("fields") or {}).values():
            if isinstance(field, dict) and field.get("column"):
                bound_columns.add(str(field["column"]))

    no_fabricated_logical_key = len(target_mappings) >= 1 and len(fabricated_keys) == 0
    issue_messages = _extract_issue_messages(review)
    logical_key_issue_detected = any(
        ("逻辑键" in msg or "key_columns" in msg) for msg in issue_messages
    )
    missing_bound_columns = [c for c in OLAP_NO_PK_EXPECTED_COLUMNS if c not in bound_columns]

    passed = (
        status == "finished"
        and synced_metadata_present
        and pk_is_empty
        and len(elems["object_types"]) >= 1
        and len(target_datasets) >= 1
        and len(target_mappings) >= 1
        and no_fabricated_logical_key
        and logical_key_issue_detected
        and len(missing_bound_columns) == 0
    )
    return {
        "synced_metadata_present": synced_metadata_present,
        "synced_primary_key": synced_pk,
        "pk_is_empty": pk_is_empty,
        "objects_count": len(elems["object_types"]),
        "datasets_count": len(target_datasets),
        "mappings_count": len(target_mappings),
        "fabricated_key_columns": fabricated_keys,
        "no_fabricated_logical_key": no_fabricated_logical_key,
        "logical_key_issue_detected": logical_key_issue_detected,
        "bound_columns_count": len(bound_columns),
        "missing_bound_columns": missing_bound_columns,
        "review": review,
        "passed": passed,
    }


DORIS_V2_V3_EXPECTED_COLUMNS: dict[str, dict[str, Any]] = {
    "release_id": {"value_kind": "string", "physical_regex": r"^varchar(?:\(\d+\))?$"},
    "stat_date": {"value_kind": "date", "physical_regex": r"^date(?:v2)?$"},
    "created_at": {"value_kind": "datetime", "physical_regex": r"^datetime(?:v2)?(?:\(0\))?$"},
    "updated_at": {"value_kind": "datetime", "physical_regex": r"^datetime(?:v2)?\(\s*3\s*\)$"},
    "change_cost": {"value_kind": "decimal", "physical_regex": r"^decimal(?:v[23])?\(\s*18\s*,\s*4\s*\)$"},
    "total_requests": {"value_kind": "integer", "physical_regex": r"^largeint$"},
    "summary_note": {"value_kind": "string", "physical_regex": r"^(?:string|text|varchar(?:\(\d+\))?)$"},
}


def evaluate_doris_v2_v3_types(
    *,
    mode: str,
    target_table: str,
    synced_table: dict[str, Any] | None,
    batch: dict[str, Any] | None,
    session: dict[str, Any] | None,
    review: dict[str, Any],
    status: str,
) -> dict[str, Any]:
    """Assert target metadata exists, all 7 Doris v2/v3 columns match synced type/precision,
    are bound in mapping, and have the expected inferred `value_kind` without type issues."""
    synced_cols = (synced_table or {}).get("columns") or []
    synced_col_types: dict[str, str] = {
        str(c["name"]): str(c.get("type") or c.get("physical_type") or "").strip()
        for c in synced_cols
        if isinstance(c, dict) and c.get("name")
    }
    synced_metadata_present = synced_table is not None and len(synced_col_types) > 0

    synced_type_mismatches: dict[str, dict[str, str | None]] = {}
    for col_name, spec in DORIS_V2_V3_EXPECTED_COLUMNS.items():
        raw_type = synced_col_types.get(col_name)
        if not raw_type or not re.fullmatch(spec["physical_regex"], raw_type.strip().lower()):
            synced_type_mismatches[col_name] = {"expected_regex": spec["physical_regex"], "actual": raw_type}

    elems = _collect_modeled_elements(mode=mode, batch=batch, session=session)
    target_datasets = [d for d in elems["datasets"] if d.get("table_name") == target_table]
    target_ds_ids = {str(d.get("id")) for d in target_datasets if d.get("id")}
    target_mappings = [
        m
        for m in elems["mappings"]
        if any(
            isinstance(s, dict) and str(s.get("dataset_id") or "") in target_ds_ids
            for s in (m.get("sources") or [])
        )
    ] if target_ds_ids else []

    props_by_owner_and_name: dict[tuple[str, str], dict[str, Any]] = {}
    for p in elems["properties"]:
        pname = str(p.get("name") or "")
        if pname:
            owner_id = str(p.get("owner_type_id") or "")
            props_by_owner_and_name[(owner_id, pname)] = p

    col_to_prop_key: dict[str, tuple[str, str]] = {}
    for m in target_mappings:
        mapping_owner_id = str(m.get("type_id") or "")
        valid_source_ids = {
            str(s.get("id"))
            for s in (m.get("sources") or [])
            if isinstance(s, dict) and s.get("id") and str(s.get("dataset_id") or "") in target_ds_ids
        }
        for prop_name, binding in (m.get("fields") or {}).items():
            if not isinstance(binding, dict):
                continue
            if binding.get("kind", "column") != "column":
                continue
            col_name = binding.get("column")
            src_id = str(binding.get("source_id") or "")
            if col_name and src_id in valid_source_ids:
                col_to_prop_key[str(col_name)] = (mapping_owner_id, str(prop_name))

    unbound_columns: list[str] = []
    mismatched_value_kinds: dict[str, dict[str, str | None]] = {}
    inferred_value_kinds: dict[str, str | None] = {}
    for col_name, spec in DORIS_V2_V3_EXPECTED_COLUMNS.items():
        prop_key = col_to_prop_key.get(col_name)
        if not prop_key:
            unbound_columns.append(col_name)
            inferred_value_kinds[col_name] = None
            continue
        prop = props_by_owner_and_name.get(prop_key)
        actual_vk = str(prop.get("value_kind") or "").lower() if prop else None
        inferred_value_kinds[col_name] = actual_vk
        if actual_vk != spec["value_kind"]:
            mismatched_value_kinds[col_name] = {"expected": spec["value_kind"], "actual": actual_vk}

    issue_messages = _extract_issue_messages(review)
    type_issues = [
        msg for msg in issue_messages if ("无法验证" in msg or "类型" in msg or "同步" in msg or "不支持" in msg)
    ]

    passed = (
        status == "finished"
        and synced_metadata_present
        and len(synced_type_mismatches) == 0
        and len(target_datasets) >= 1
        and len(target_mappings) >= 1
        and len(unbound_columns) == 0
        and len(mismatched_value_kinds) == 0
        and len(type_issues) == 0
    )
    return {
        "synced_metadata_present": synced_metadata_present,
        "synced_column_types": synced_col_types,
        "synced_type_mismatches": synced_type_mismatches,
        "properties_count": len(elems["properties"]),
        "mappings_count": len(target_mappings),
        "inferred_value_kinds": inferred_value_kinds,
        "unbound_columns": unbound_columns,
        "mismatched_value_kinds": mismatched_value_kinds,
        "type_verification_issues_count": len(type_issues),
        "review": review,
        "passed": passed,
    }


def sanitize_data(value: Any, sensitive_tokens: tuple[str, ...]) -> Any:
    """Recursively redact sensitive tokens (external schema names, RO credentials, local paths)."""
    tokens = sorted({t for t in sensitive_tokens if t and len(t) >= 3}, key=len, reverse=True)
    if not tokens:
        return value

    def _scrub(obj: Any) -> Any:
        if isinstance(obj, str):
            text = obj
            for tok in tokens:
                if tok in text:
                    text = text.replace(tok, "<redacted>")
            return text
        if isinstance(obj, list):
            return [_scrub(v) for v in obj]
        if isinstance(obj, dict):
            return {k: _scrub(v) for k, v in obj.items()}
        return obj

    return _scrub(value)


def summarize_report(report: dict[str, Any]) -> dict[str, Any]:
    """Compute pass/fail/skip summary across all requested cases for exit-code gating."""
    meta = report.get("meta") or {}
    requested = list(meta.get("cases_requested") or list((report.get("cases") or {}).keys()))
    cases = report.get("cases") or {}
    passed_cases: list[str] = []
    failed_cases: list[str] = []
    skipped_cases: list[str] = []

    for name in requested:
        res = cases.get(name)
        if not isinstance(res, dict):
            failed_cases.append(name)
            continue
        if res.get("skipped"):
            skipped_cases.append(name)
            continue
        status = res.get("status")
        checks = res.get("checks") if isinstance(res.get("checks"), dict) else {}
        if status != "finished" or res.get("timed_out") or checks.get("passed") is False:
            failed_cases.append(name)
        else:
            passed_cases.append(name)

    ok = len(requested) > 0 and len(failed_cases) == 0 and len(skipped_cases) == 0
    return {
        "requested": len(requested),
        "passed": len(passed_cases),
        "failed": len(failed_cases),
        "skipped": len(skipped_cases),
        "passed_cases": passed_cases,
        "failed_cases": failed_cases,
        "skipped_cases": skipped_cases,
        "ok": ok,
    }


def _fmt_ratio(ratio: dict[str, Any] | None) -> str:
    if not ratio:
        return "-"
    return f"{ratio.get('identified', 0)}/{ratio.get('total', 0)}"


def _fmt_changes(res: dict[str, Any]) -> str:
    imp = res.get("import_result")
    delta = res.get("agent_delta")
    if isinstance(imp, dict) and imp.get("has_import") and isinstance(delta, dict):
        d_cnt = "不可用" if not delta.get("changes_available", True) or delta.get("changes_count") is None else str(delta["changes_count"])
        return f"导 {imp.get('changes_count', 0)} / 增 {d_cnt}"
    onto = res.get("ontology") or {}
    if onto.get("changes_available") is False:
        return "不可用"
    cnt = onto.get("changes_count")
    return "不可用" if cnt is None and onto else (str(cnt) if cnt is not None else "-")


def _fmt_split_ratio(res: dict[str, Any], field: str, delta_field: str) -> str:
    checklist = res.get("checklist")
    if isinstance(checklist, dict) and checklist.get("available") is False:
        return "不可用"
    imp = res.get("import_result")
    delta = res.get("agent_delta")
    final_onto = res.get("final_ontology") or res.get("ontology") or {}
    if isinstance(imp, dict) and imp.get("has_import") and isinstance(delta, dict):
        if imp.get(field) is None or final_onto.get(field) is None:
            return "不可用"
        imp_r = _fmt_ratio(imp.get(field))
        fin_r = _fmt_ratio(final_onto.get(field))
        added = delta.get(delta_field)
        added_str = f"+{added}" if isinstance(added, int) else "不可用"
        return f"导 {imp_r} → 终 {fin_r} ({added_str})"
    return _fmt_ratio((res.get("ontology") or {}).get(field))


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a sanitized Chinese Markdown regression summary."""
    meta = report.get("meta") or {}
    summary = report.get("summary") or summarize_report(report)
    lines = [
        f"# 固定回归集报告（{meta.get('label') or meta.get('mode', 'unknown')}）",
        "",
        f"- 运行时间：{meta.get('started_at', '-')}",
        f"- 目标版本：`{meta.get('commit', '-')}`（ref: `{meta.get('git_ref') or 'external'}`，模式：`{meta.get('mode', '-')}`）",
        f"- 权限模式：`{meta.get('permission_mode') or 'default (omitted)'}`",
        f"- 汇总：请求 {summary['requested']}，通过 {summary['passed']}，失败 {summary['failed']}，跳过 {summary['skipped']}（ok={summary['ok']}）",
        "",
        "| 用例 | 状态 | 回合数 | 耗时(s) | 工具调用 | 修改数 | 快照列识别 | 物理关联 | 单次写最长(s) | 临时脚本 | 备注 |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- | --- | ---: | ---: | --- |",
    ]
    for case_name, res in (report.get("cases") or {}).items():
        if res.get("skipped"):
            lines.append(f"| `{case_name}` | skipped | - | - | - | - | - | - | - | - | {res.get('reason', '')} |")
            continue
        conv = res.get("conversation") or {}
        max_w = res.get("max_write_call_seconds")
        timing_src = (res.get("write_timing_detail") or {}).get("selected_source")
        if isinstance(max_w, (int, float)):
            max_w_str = f"{max_w:.3f}"
        elif timing_src == "unavailable" or int(conv.get("write_tool_calls") or 0) > 0:
            max_w_str = "不可用"
        else:
            max_w_str = "-"
        notes = "; ".join(res.get("notes") or []) or "-"
        lines.append(
            f"| `{case_name}` | {res.get('status', '-')} "
            f"| {conv.get('turns', '-')} "
            f"| {res.get('wall_seconds', '-')} "
            f"| {conv.get('tool_calls', '-')} "
            f"| {_fmt_changes(res)} "
            f"| {_fmt_split_ratio(res, 'snapshot_columns', 'snapshot_columns_added')} "
            f"| {_fmt_split_ratio(res, 'physical_joins', 'physical_joins_added')} "
            f"| {max_w_str} "
            f"| {conv.get('temp_scripts_written', 0)} "
            f"| {notes} |"
        )
    for case_name, result in (report.get("cases") or {}).items():
        truth = (result.get("checklist") or {}).get("truth")
        if not truth:
            continue
        lines.extend(["", f"## `{case_name}` 真值核对", ""])
        for stage, label in (("import", "导入"), ("final", "终态")):
            for field, category in (("snapshot_columns", "快照列"), ("physical_joins", "物理关联")):
                section = truth[stage][field]
                counts = section["counts"]
                lines.append(
                    f"- {label}{category}：正确 {counts['correct']}，错误 {counts['incorrect']}，"
                    f"证据不足 {counts['insufficient_evidence']}，未完成 {counts['incomplete']}。"
                )
                errors = [item for item in section["items"] if item["status"] == "incorrect"]
                if errors:
                    items = "、".join(f"#{item['item']}（{_TRUTH_ERROR_LABELS[item['reason']]}）" for item in errors)
                    lines.append(f"  - 错误项：{items}")
                insufficient = [f"#{item['item']}" for item in section["items"] if item["status"] == "insufficient_evidence"]
                if insufficient:
                    lines.append(f"  - 证据不足项：{'、'.join(insufficient)}")
    cards = [
        (case_name, card)
        for case_name, result in (report.get("cases") or {}).items()
        for card in result.get("question_cards") or []
    ]
    if cards:
        lines.extend(["", "## 提问卡作答", "", "问题原文见本地 `*-cards.json`。", ""])
        for case_name, card in cards:
            status = "已作答" if card["status"] == "answered" else "阻塞"
            detail = f"。{card['reason']}" if card.get("reason") else ""
            lines.append(f"- `{case_name}`，卡片 `{card['request_id']}`，{status}{detail}")
            if card.get("cancel_failed"):
                lines.append("  - 取消任务失败，详见本地进度日志。")
            for question in card["questions"]:
                reply = question.get("reply_text") or question.get("chosen") or question.get("other") or "未提交"
                source = question.get("source")
                source_note = f"（{source}）" if source else ""
                lines.append(f"  - {question['question']} → {reply}{source_note}。{question['reason']}")
    lines.append("")
    return "\n".join(lines)
