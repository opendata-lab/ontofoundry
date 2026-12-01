"""Paths and ready-to-copy commands for this run, so the agent never composes them.

Most failed tool calls in real runs were paths: /tmp or absolute paths that the
DataAgent sandbox rejects, references read from the wrong directory, fragments
checked before they were written, and arguments mixed up between scripts. The
scripts print the exact commands for the current workspace instead.
"""

import argparse
import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
PARTS = Path("modeling/parts")
# One run's work under modeling/: kept together while it can still be continued,
# archived together otherwise (init) or once stored (merge). tmp/ holds what the
# agent derived from the materials, so a continued run need not read them again.
WORK_FILES = ("parts", "checks", "tmp", "plan.md", "notes.md", "entities.json", "issues.json")
PY = '"$DATAAGENT_PYTHON_BIN"'
COLLECTIONS = {
    "object_type": "object_types",
    "property": "properties",
    "link_type": "link_types",
    "rule": "rules",
    "metric": "metrics",
    "dataset": "datasets",
    "mapping": "mappings",
    "value_type": "value_types",
    "action": "actions",
}
INSTANCE_KINDS = frozenset({"material_object", "material_link"})
TARGET_KINDS = COLLECTIONS.keys() | INSTANCE_KINDS


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(handle, "wb") as target:
            target.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def encode(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode()


def preview(value):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text if len(text.encode()) <= 160 else text.encode()[:150].decode("utf-8", "ignore") + "…"


def relative(path):
    """A path as written from the workspace (the process working directory)."""
    return os.path.relpath(Path(path).resolve(), Path.cwd().resolve())


def script_path(script):
    """Where this skill's script actually is, as a command can name it.

    Inside the workspace the relative path; otherwise the skill's own
    directory, never a "../" climb, which sandboxes refuse. Nothing here
    depends on a particular agent runtime.
    """
    target = (SKILL_DIR / "scripts" / script).resolve()
    shown = relative(target)
    return shlex.quote(str(target) if shown.startswith("..") else shown)


def current_work_pack():
    """The --work-pack this script was called with, if any."""
    return next((sys.argv[i + 1] for i, a in enumerate(sys.argv[:-1]) if a == "--work-pack"), None)


def command(script, *args):
    """A ready-to-copy command. <工作包> becomes this run's work pack when known;
    any placeholder left is quoted, so Bash never reads <x> as a redirect."""
    known = current_work_pack()
    filled = [known if a == "<工作包>" and known else str(a) for a in args]
    return " ".join([PY, script_path(script), *map(shlex.quote, filled)])


def error(code, reason, state, next_step=None, retry=True):
    """错误 [CODE]：原因。状态。下一步：命令 — the one shape every script uses."""
    parts = [f"错误 [{code}]：{reason.rstrip('。')}。", f"{state.rstrip('。')}。"]
    if next_step:
        parts.append(f"下一步：{next_step}")
    elif not retry:
        parts.append("同参重试无效。")
    return "".join(parts)


def plan_not_approved():
    """The refusal to print while a plan-mode run waits for the user's approval.

    DataAgent publishes the run's plan state to commands as
    DATAAGENT_PLAN_STATE (pending until the user approves the plan). Outside
    plan mode the variable is absent and nothing is held.
    """
    if os.environ.get("DATAAGENT_PLAN_STATE") != "pending":
        return None
    return error(
        "PLAN_NOT_APPROVED",
        "计划还没获批准，不能检查片段或生成结果",
        "未读取或写入任何文件",
        "把概念清单或问题清单写进计划，调用 ExitPlanMode 提交；用户要求调整时按意见修改后重新提交，获批准后再继续",
    )


def notice(code, what, next_step=None):
    """提示 [CODE]: the call succeeded, with something the agent should know."""
    return f"提示 [{code}]：{what.rstrip('。')}。" + (f"下一步：{next_step}" if next_step else "")


def usage(work_pack="<工作包>"):
    """The commands every step uses, filled with this run's work pack when known."""
    return [
        f"按 entities.json 展开 01、02、03（抽取时）：{command('expand_tables.py', '--work-pack', work_pack)}",
        f"合并并提交（平台检查，失败时列出全部问题）：{command('prepare_result.py', '--work-pack', work_pack, 'modeling/parts/')}",
        f"仅答疑不改提案：{command('prepare_result.py', '--work-pack', work_pack, '--no-changes')}",
        f"读材料：{command('read_input.py', '<材料路径>')}",
        f"读已有元素（一次可查多个）：{command('show_element.py', '--work-pack', work_pack, '<名称或id>', '<名称2>')}",
    ]


def existing(folder, pattern="*"):
    folder = Path(folder)
    found = sorted(p.name for p in folder.glob(pattern) if p.is_file()) if folder.is_dir() else []
    if len(found) > 20:
        return "、".join(found[:20]) + f" 等 {len(found)} 个（另有 {len(found) - 20} 个未列出）"
    return "、".join(found) or "无"


class HintParser(argparse.ArgumentParser):
    """On a wrong argument, print the correct commands instead of only argparse usage."""

    def error(self, message):
        work_pack = current_work_pack() or "<工作包>"
        script = Path(sys.argv[0]).name
        print(error("INVALID_ARGUMENT", f"{script} 参数错误：{message}", "脚本未执行",
                    f"按本脚本用法改正参数：{self.format_usage().strip()}"))
        print("本轮常用命令（路径已填好，可直接复制）：")
        for line in usage(work_pack):
            print("  " + line)
        raise SystemExit(2)


def fragment_paths(raw):
    """A file or directory path, or a short name: "01" → modeling/parts/01-*.json, "01-types" → its .json."""
    path = Path(raw)
    if path.is_dir():
        return sorted(p for p in path.glob("*.json") if p.is_file()) or [path]
    if path.exists():
        return [path]
    if re.fullmatch(r"\d+[a-z]?", raw):  # "01" → 01-types.json; "01b" → 01b-types.json
        return sorted(PARTS.glob(f"{raw}-*.json")) or [path]
    named = PARTS / f"{raw.removesuffix('.json')}.json"
    return [named] if named.is_file() else [path]


def without_material_hashes(value):
    """Shown definitions and examples name a material by id; the platform
    fills material_sha256 (SC-08), so the agent never copies a 64-digit hash."""
    if isinstance(value, dict):
        return {k: without_material_hashes(v) for k, v in value.items()
                if not (k == "material_sha256" and value.get("kind") == "material")}
    if isinstance(value, list):
        return [without_material_hashes(v) for v in value]
    return value
