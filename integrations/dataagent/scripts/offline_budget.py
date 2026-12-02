"""Offline byte budgets for DataAgent skills and agent prompts. No model or network calls."""

import argparse
import hashlib
import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]

SKILL_ENTRY_LIMIT = 1100
AGENT_SYSTEM_BODY_LIMIT = 450
MODELING_REFERENCE_LIMIT = 4500
MODELING_REFERENCES_TOTAL_LIMIT = 18000
GROUNDING_STEP_LIMITS = {
    "references/steps/ground.md": 4000,
    "references/steps/answer.md": 2500,
    "output-schema.json": 8192,
}


def measure(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return {
        "bytes": len(data),
        "characters": len(data.decode("utf-8")),
        "bytes/3": round(len(data) / 3, 1),
        "range_bytes/4_to_bytes/2": [round(len(data) / 4, 1), round(len(data) / 2, 1)],
        "sha256": hashlib.sha256(data).hexdigest(),
        "lines": len(data.splitlines()),
    }


def byte_report():
    agent_file = (BASE / "agents/agent_ontofoundry.md").read_text(encoding="utf-8")
    system_body = agent_file.split("系统提示词：", 1)[1].strip() + "\n"

    modeling_dir = BASE / "skills/ontology-modeling"
    grounding_dir = BASE / "skills/semantic-grounding"

    modeling_entry = (modeling_dir / "SKILL.md").read_bytes()
    grounding_entry = (grounding_dir / "SKILL.md").read_bytes()

    modeling_refs = sorted((modeling_dir / "references").glob("*.md"))
    modeling_refs_bytes = sum(path.stat().st_size for path in modeling_refs)

    limits = {
        "建模Agent系统正文": (len(system_body.encode("utf-8")), AGENT_SYSTEM_BODY_LIMIT),
        "ontology-modeling入口": (len(modeling_entry), SKILL_ENTRY_LIMIT),
        "semantic-grounding入口": (len(grounding_entry), SKILL_ENTRY_LIMIT),
        "ontology-modeling专题总计": (modeling_refs_bytes, MODELING_REFERENCES_TOTAL_LIMIT),
    }

    components = {
        "建模Agent系统正文": measure(system_body),
        "ontology-modeling入口": measure(modeling_entry),
        "semantic-grounding入口": measure(grounding_entry),
    }

    for path in modeling_refs:
        label = f"ontology-modeling/{path.relative_to(modeling_dir).as_posix()}"
        data = path.read_bytes()
        components[label] = measure(data)
        limits[label] = (len(data), MODELING_REFERENCE_LIMIT)

    for rel, limit in GROUNDING_STEP_LIMITS.items():
        path = grounding_dir / rel
        label = f"semantic-grounding/{rel}"
        data = path.read_bytes()
        components[label] = measure(data)
        limits[label] = (len(data), limit)

    return {
        "components": components,
        "agent_configuration_file": measure(agent_file),
        "system_body_lines": len(system_body.splitlines()),
        "limits": {
            key: {"bytes": size, "limit": limit, "pass": size <= limit}
            for key, (size, limit) in limits.items()
        },
        "all_limits_pass": all(size <= limit for size, limit in limits.values()),
        "method": "UTF-8 bytes/3 中心估计，bytes/4–bytes/2 区间，非模型 tokenizer。",
    }


def main():
    parser = argparse.ArgumentParser(description="检查 DataAgent 技能与 Agent 系统提示词的离线字节预算")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = {
        "budget": byte_report(),
    }
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return int(not report["budget"]["all_limits_pass"])


if __name__ == "__main__":
    raise SystemExit(main())
