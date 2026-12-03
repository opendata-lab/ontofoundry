#!/usr/bin/env python3
"""One-command CLI entrypoint for the OntoFoundry fixed modeling regression suite.

Examples:
    # Check Doris + DataAgent readiness
    python3 scripts/regression/run_regression.py check-env \\
      --doris-schemas schema_a,schema_b --material /path/to/material.ossie.json

    # Run full baseline against v0.6.0 on an isolated port (never :8900)
    python3 scripts/regression/run_regression.py run \\
      --git-ref v0.6.0 --label v0.6.0-baseline \\
      --env-file /path/to/api.env \\
      --doris-schemas schema_a,schema_b --material /path/to/material.ossie.json

    # Run against the simplified branch (auto-detects MCP mode)
    python3 scripts/regression/run_regression.py run \\
      --git-ref HEAD --label simplify-candidate \\
      --env-file /path/to/api.env \\
      --modeling-mcp-token "$ONTOFOUNDRY_MODELING_MCP_TOKEN" \\
      --doris-schemas schema_a,schema_b --material /path/to/material.ossie.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _ensure_scripts_on_path() -> None:
    scripts_dir = Path(__file__).resolve().parents[1]
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))


def _add_common_flags(parser: argparse.ArgumentParser, all_cases: tuple[str, ...]) -> None:
    parser.add_argument("--mode", choices=("auto", "legacy", "simplified"), default="auto")
    parser.add_argument("--git-ref", default=None, help="Git ref to check out in a temporary worktree (e.g. v0.6.0)")
    parser.add_argument("--api-url", default=None, help="Existing OntoFoundry API URL (skips spawning local API)")
    parser.add_argument("--api-port", type=int, default=18060, help="Isolated local OntoFoundry API port (never 8900)")
    parser.add_argument("--public-api-host", default="host.docker.internal")
    parser.add_argument("--python-bin", type=Path, default=None)
    parser.add_argument("--env-file", type=Path, default=None, help="Local .env file with DataAgent settings")
    parser.add_argument("--dataagent-url", default="http://127.0.0.1:8902", help="Isolated DataAgent eval URL")
    parser.add_argument("--dataagent-container", default="dataagent-backend-eval")
    parser.add_argument("--dataagent-agent-id", default=None)
    parser.add_argument("--dataagent-access-key", default=None)
    parser.add_argument("--modeling-mcp-token", default=None)
    parser.add_argument("--postgres-url", default=None)
    parser.add_argument("--postgres-port", type=int, default=15432)
    parser.add_argument("--doris-host", default="127.0.0.1")
    parser.add_argument("--doris-port", type=int, default=9030)
    parser.add_argument("--doris-sql-container", default="dataagent-mysql")
    parser.add_argument("--doris-schemas", default=None, help="Comma-separated Doris simulation schemas")
    parser.add_argument(
        "--synthetic-schema",
        default=None,
        help="Optional synthetic Doris schema name (default: unique per-run of_reg_synth_<hex>)",
    )
    parser.add_argument("--material", type=Path, default=None, help="Path to external Ossie material file")
    parser.add_argument(
        "--arch164-checklist",
        "--expected-checklist",
        dest="arch164_checklist",
        type=Path,
        default=None,
        help="Private JSON checklist file (outside repo) with snapshot_tables, physical_join_links, and baseline thresholds for arch164",
    )
    parser.add_argument("--permission-mode", default=None, choices=(None, "default", "acceptEdits", "plan"))
    parser.add_argument(
        "--cases",
        default=",".join(all_cases),
        help=f"Comma-separated cases to run (default: {','.join(all_cases)})",
    )
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--private-dir", type=Path, default=None)
    parser.add_argument("--label", default="")
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--case-timeout", type=int, default=1800)
    parser.add_argument("--keep-env", action="store_true")


def _build_config(args: argparse.Namespace):
    from regression.config import RegressionConfig

    cases = tuple(c.strip() for c in str(args.cases).split(",") if c.strip())
    schemas = tuple(s.strip() for s in (args.doris_schemas or "").split(",") if s.strip())
    cfg = RegressionConfig(
        mode=args.mode,
        git_ref=args.git_ref,
        api_url=args.api_url,
        api_port=args.api_port,
        public_api_host=args.public_api_host,
        python_bin=args.python_bin,
        env_file=args.env_file,
        dataagent_url=args.dataagent_url,
        dataagent_container=args.dataagent_container or None,
        dataagent_agent_id=args.dataagent_agent_id,
        dataagent_access_key=args.dataagent_access_key,
        modeling_mcp_token=args.modeling_mcp_token,
        postgres_url=args.postgres_url,
        postgres_port=args.postgres_port,
        doris_host=args.doris_host,
        doris_port=args.doris_port,
        doris_sql_container=args.doris_sql_container or None,
        doris_schemas=schemas,
        synthetic_schema=args.synthetic_schema,
        material_path=args.material,
        arch164_checklist_path=args.arch164_checklist,
        permission_mode=args.permission_mode,
        cases=cases,
        output_dir=args.output_dir,
        private_dir=args.private_dir,
        label=args.label,
        poll_interval_seconds=args.poll_interval,
        case_timeout_seconds=args.case_timeout,
        keep_env=args.keep_env,
    )
    cfg.resolve_paths_and_env()
    return cfg


def main(argv: list[str] | None = None) -> int:
    _ensure_scripts_on_path()
    from regression.config import ALL_CASES
    from regression.metrics import render_markdown_report
    from regression.runner import RegressionRunner, check_environment

    parser = argparse.ArgumentParser(description="OntoFoundry fixed modeling regression suite.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run the fixed regression suite end to end")
    _add_common_flags(p_run, ALL_CASES)

    p_check = sub.add_parser("check-env", help="Verify Doris and DataAgent readiness")
    _add_common_flags(p_check, ALL_CASES)

    p_render = sub.add_parser("render", help="Render Markdown summary from a saved report.json")
    p_render.add_argument("report_json", type=Path)

    args = parser.parse_args(argv)
    if args.command == "render":
        report = json.loads(args.report_json.read_text(encoding="utf-8"))
        print(render_markdown_report(report))
        return 0

    cfg = _build_config(args)
    if args.command == "check-env":
        result = check_environment(cfg)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["doris"]["backend_alive"] else 1

    runner = RegressionRunner(cfg)
    report = runner.run_all()
    print(render_markdown_report(report))
    assert cfg.output_dir is not None
    print(f"Sanitized report written to: {cfg.output_dir / 'report.md'}")
    print(f"JSON metrics written to:     {cfg.output_dir / 'report.json'}")
    summary = report.get("summary") or {}
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
