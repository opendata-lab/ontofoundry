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

LEGACY_WRITE_TOOL_KINDS = frozenset({"bash:prepare_result.py"})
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
            return f"bash:{script.group(1)}"
        parts = command.split()
        return "bash:" + (parts[0] if parts else "?")
    if lower in {"read", "read_file"}:
        path = str(tool_input.get("path") or tool_input.get("file_path") or "")
        return "read:" + (Path(path).name if path else "?")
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


def parse_api_log_write_durations(
    api_log_path: Path | None,
    *,
    started_at: datetime.datetime,
    ended_at: datetime.datetime,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Parse OntoFoundry JSON request logs to measure server-side write call latency."""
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
        # If the MCP endpoint logs tool_name, keep only write tools; otherwise record all
        # POST /mcp/modeling calls in window with tool_name metadata if present.
        mcp_tool = rec.get("tool_name") or rec.get("mcp_tool")
        if is_mcp_modeling and mcp_tool and not any(w in str(mcp_tool) for w in MCP_WRITE_TOOL_NAMES):
            continue

        if is_legacy_submit or is_mcp_modeling:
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


def extract_ontology_metrics(
    *,
    batch: dict[str, Any] | None = None,
    draft: dict[str, Any] | None = None,
    changes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute unified modeling quality metrics for either proposal batch or direct draft."""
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
    change_count = len(changes) if changes is not None else len(all_elements)

    return {
        "source": "session_draft",
        "changes_count": change_count,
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


def _fmt_ratio(ratio: dict[str, Any] | None) -> str:
    if not ratio:
        return "-"
    return f"{ratio.get('identified', 0)}/{ratio.get('total', 0)}"


def render_markdown_report(report: dict[str, Any]) -> str:
    """Render a sanitized Chinese Markdown regression summary."""
    meta = report.get("meta") or {}
    lines = [
        f"# 固定回归集报告（{meta.get('label') or meta.get('mode', 'unknown')}）",
        "",
        f"- 运行时间：{meta.get('started_at', '-')}",
        f"- 目标版本：`{meta.get('commit', '-')}`（ref: `{meta.get('git_ref') or 'external'}`，模式：`{meta.get('mode', '-')}`）",
        f"- 权限模式：`{meta.get('permission_mode') or 'default (omitted)'}`",
        "",
        "| 用例 | 状态 | 回合数 | 耗时(s) | 工具调用 | 修改数 | 快照列识别 | 物理关联 | 单次写最长(s) | 临时脚本 | 备注 |",
        "| --- | --- | ---: | ---: | ---: | ---: | --- | --- | ---: | ---: | --- |",
    ]
    for case_name, res in (report.get("cases") or {}).items():
        if res.get("skipped"):
            lines.append(f"| `{case_name}` | skipped | - | - | - | - | - | - | - | - | {res.get('reason', '')} |")
            continue
        conv = res.get("conversation") or {}
        onto = res.get("ontology") or {}
        max_w = res.get("max_write_call_seconds")
        max_w_str = f"{max_w:.3f}" if isinstance(max_w, (int, float)) else "-"
        notes = "; ".join(res.get("notes") or []) or "-"
        lines.append(
            f"| `{case_name}` | {res.get('status', '-')} "
            f"| {conv.get('turns', '-')} "
            f"| {res.get('wall_seconds', '-')} "
            f"| {conv.get('tool_calls', '-')} "
            f"| {onto.get('changes_count', '-')} "
            f"| {_fmt_ratio(onto.get('snapshot_columns'))} "
            f"| {_fmt_ratio(onto.get('physical_joins'))} "
            f"| {max_w_str} "
            f"| {conv.get('temp_scripts_written', 0)} "
            f"| {notes} |"
        )
    lines.append("")
    return "\n".join(lines)
