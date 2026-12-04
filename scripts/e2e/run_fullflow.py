#!/usr/bin/env python3
"""One-command runner for OntoFoundry full-flow E2E test (Frontend + Backend + DataAgent).

Usage:
    apps/api/.venv/bin/python scripts/e2e/run_fullflow.py

All raw transcripts, screenshots, logs, and reports are written outside the repo under
`~/.local/share/ontofoundry-fullflow/<run_id>/` (mode 0700).
Secrets and random per-run tokens are never printed or written into reports.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.e2e.dataagent_setup import (
    FORBIDDEN_PORT,
    MODELING_EXPECTED_TOOLS,
    MODELING_SANDBOX_TOOLS,
    QA_EXPECTED_TOOLS,
    DataAgentEvalClient,
    parse_agent_system_prompt,
    verify_qa_transcript,
    extract_tool_calls,
    verify_read_material_called,
)
from scripts.e2e.doris_readonly_mcp import DorisReadonlyMcpServer
from scripts.e2e.fixtures import (
    MATERIAL_ONLY_METRIC_NAME,
    MATERIAL_ONLY_METRIC_TITLE,
    QA_EXPECTED_ORDER_TOTAL,
    QA_STORE_ID,
    QA_STORE_NAME,
    SAMPLE_INSTANCE_MARKERS,
    RetailFixture,
    build_business_spec_markdown,
    cleanup_retail_fixture,
    create_retail_fixture,
    find_material_only_line_range,
)
from scripts.regression.doris_fixtures import DorisClient


def now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def detect_lan_ip() -> str:
    """Detect a non-loopback IPv4 LAN address for Step 8 (non-secure HTTP context)."""
    for iface in ("en0", "en1"):
        proc = subprocess.run(
            ["ipconfig", "getifaddr", iface],
            capture_output=True,
            text=True,
            check=False,
        )
        candidate = proc.stdout.strip()
        if candidate and not candidate.startswith("127."):
            return candidate
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()
    raise RuntimeError("Could not detect a non-loopback LAN IPv4 address; pass --lan-ip explicitly")


def verify_mcp_modeling_rejected_on_readonly(
    *,
    api_url: str,
    workspace_id: str,
    modeling_token: str,
) -> tuple[bool, int]:
    """Assert the read-only QA MCP endpoint rejects the modeling MCP token (design MM-14)."""
    req = urllib.request.Request(
        f"{api_url}/api/v1/workspaces/{workspace_id}/mcp",
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
            "Authorization": f"Bearer {modeling_token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return False, resp.status
    except urllib.error.HTTPError as exc:
        return exc.code == 401, exc.code


def verify_modeling_mcp_tools(*, api_url: str, modeling_token: str) -> list[str]:
    """Probe /api/v1/mcp/modeling tools/list directly and verify all 8 tools are exposed."""
    req = urllib.request.Request(
        f"{api_url}/api/v1/mcp/modeling",
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
            "Authorization": f"Bearer {modeling_token}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    tools = [str(t["name"]) for t in (data.get("result", {}).get("tools") or [])]
    if set(tools) != MODELING_EXPECTED_TOOLS:
        raise RuntimeError(
            f"Modeling MCP tools mismatch: expected {sorted(MODELING_EXPECTED_TOOLS)}, got {sorted(tools)}"
        )
    return sorted(tools)


class FullflowOrchestrator:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.run_id = (
            now_utc().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
        )
        base_state = Path(
            os.environ.get(
                "FULLFLOW_STATE_DIR",
                str(Path.home() / ".local" / "share" / "ontofoundry-fullflow"),
            )
        ).expanduser()
        self.run_dir = base_state / self.run_id
        self.screenshots_dir = self.run_dir / "screenshots"
        self.transcripts_dir = self.run_dir / "transcripts"
        self.logs_dir = self.run_dir / "logs"

        self.python_bin = Path(args.python_bin) if args.python_bin else (
            REPO_ROOT / "apps" / "api" / ".venv" / "bin" / "python"
        )
        if not self.python_bin.exists():
            self.python_bin = Path(sys.executable)

        self.doris = DorisClient(
            host=args.doris_host,
            port=args.doris_port,
            root_user=args.doris_root_user,
            root_password=args.doris_root_password,
            sql_container=args.doris_sql_container or None,
            sql_host=args.doris_sql_host,
        )
        self.da = DataAgentEvalClient(
            base_url=args.dataagent_url,
            container_name=args.dataagent_container,
            website_id="ontofoundry",
            user_id="admin",
        )

        # Runtime state for cleanup
        self.fixture: RetailFixture | None = None
        self.pg_container: str | None = None
        self.api_proc: subprocess.Popen[bytes] | None = None
        self.doris_mcp: DorisReadonlyMcpServer | None = None
        self.modeling_token = secrets.token_hex(24)
        self.readonly_mcp_token = secrets.token_hex(24)
        self.doris_mcp_token = secrets.token_hex(24)
        self.admin_username = "admin"
        self.admin_password = secrets.token_hex(12)
        self.session_secret = secrets.token_hex(24)
        self.modeling_agent_id = ""
        self.qa_agent_id = ""
        self.model_selection: tuple[str, str] | None = None
        self.lan_ip = args.lan_ip or detect_lan_ip()

    def log(self, phase: str, msg: str) -> None:
        line = f"{now_utc():%Y-%m-%d %H:%M:%S} [{phase}] {msg}"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        with (self.logs_dir / "orchestrator.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        print(line, flush=True)

    def _validate_ports(self) -> None:
        for label, port in (
            ("api_port", self.args.api_port),
            ("postgres_port", self.args.postgres_port),
            ("doris_mcp_port", self.args.doris_mcp_port),
        ):
            if port == FORBIDDEN_PORT:
                raise ValueError(f"Refusing to use forbidden port {FORBIDDEN_PORT} for {label}")

    def _build_frontend_if_needed(self) -> Path:
        dist_dir = REPO_ROOT / "apps" / "web" / "dist"
        if self.args.skip_build and (dist_dir / "index.html").is_file():
            self.log("setup", "Skipping frontend build (--skip-build); reusing apps/web/dist")
            return dist_dir
        self.log("setup", "Building frontend bundle (npm run build -w ontofoundry-web)")
        build_log = self.logs_dir / "web-build.log"
        with build_log.open("w", encoding="utf-8") as out:
            proc = subprocess.run(
                ["npm", "run", "build", "-w", "ontofoundry-web"],
                cwd=REPO_ROOT,
                stdout=out,
                stderr=subprocess.STDOUT,
                check=False,
            )
        if proc.returncode != 0:
            raise RuntimeError(f"Frontend build failed (exit {proc.returncode}); see {build_log}")
        if not (dist_dir / "index.html").is_file():
            raise RuntimeError("Frontend build succeeded but apps/web/dist/index.html is missing")
        return dist_dir

    def _start_postgres(self) -> str:
        self.pg_container = f"of-fullflow-pg-{secrets.token_hex(4)}"
        pg_pass = secrets.token_hex(12)
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                self.pg_container,
                "-e",
                "POSTGRES_USER=of_ff",
                "-e",
                f"POSTGRES_PASSWORD={pg_pass}",
                "-e",
                "POSTGRES_DB=of_ff",
                "-p",
                f"127.0.0.1:{self.args.postgres_port}:5432",
                self.args.postgres_image,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        for _ in range(40):
            probe = subprocess.run(
                ["docker", "exec", self.pg_container, "pg_isready", "-U", "of_ff", "-d", "of_ff"],
                capture_output=True,
                check=False,
            )
            if probe.returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError(f"Disposable Postgres {self.pg_container} failed to become ready")
        self.log("setup", f"Started disposable Postgres `{self.pg_container}` on :{self.args.postgres_port}")
        return f"postgresql+psycopg://of_ff:{pg_pass}@127.0.0.1:{self.args.postgres_port}/of_ff"

    def _write_temp_auth_config(self) -> Path:
        auth_path = self.run_dir / "auth_config.py"
        auth_path.write_text(
            "\n".join(
                [
                    f"LOCAL_USERS = [{{'username': {self.admin_username!r}, 'password': {self.admin_password!r}}}]",
                    f"ADMIN_USERS = [{self.admin_username!r}]",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        os.chmod(auth_path, 0o600)
        return auth_path

    def _start_api(self, pg_url: str, web_dist: Path, auth_config_path: Path) -> str:
        cors_origins = ",".join(
            [
                f"http://127.0.0.1:{self.args.api_port}",
                f"http://localhost:{self.args.api_port}",
                f"http://{self.lan_ip}:{self.args.api_port}",
            ]
        )
        run_env = {
            **os.environ,
            "ONTOFOUNDRY_DATABASE_URL": pg_url,
            "ONTOFOUNDRY_DATA_DIR": str(self.run_dir / "platform-files"),
            "ONTOFOUNDRY_WEB_DIST": str(web_dist),
            "ONTOFOUNDRY_SEED_DEMO": "false",
            "ONTOFOUNDRY_AUTH_MODE": "login",
            "ONTOFOUNDRY_AUTH_CONFIG": str(auth_config_path),
            "ONTOFOUNDRY_SESSION_SECRET": self.session_secret,
            "ONTOFOUNDRY_COOKIE_SECURE": "false",
            "ONTOFOUNDRY_CORS_ORIGINS": cors_origins,
            "ONTOFOUNDRY_DATAAGENT_BASE_URL": self.args.dataagent_url,
            "ONTOFOUNDRY_DATAAGENT_API_PREFIX": "/api/v1/nl2sql",
            "ONTOFOUNDRY_DATAAGENT_WEBSITE_ID": "ontofoundry",
            "ONTOFOUNDRY_DATAAGENT_AGENT_ID": self.modeling_agent_id,
            "ONTOFOUNDRY_PUBLIC_BASE_URL": f"http://host.docker.internal:{self.args.api_port}",
            "ONTOFOUNDRY_MCP_TOKEN": self.readonly_mcp_token,
            "ONTOFOUNDRY_MODELING_MCP_TOKEN": self.modeling_token,
            "PYTHONPATH": str(REPO_ROOT / "apps" / "api" / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        alembic_ini = REPO_ROOT / "apps" / "api" / "src" / "ontofoundry_api" / "alembic.ini"
        mig_log = self.logs_dir / "alembic.log"
        with mig_log.open("w", encoding="utf-8") as out:
            subprocess.run(
                [str(self.python_bin), "-m", "alembic", "-c", str(alembic_ini), "upgrade", "head"],
                cwd=self.run_dir,
                env=run_env,
                stdout=out,
                stderr=subprocess.STDOUT,
                check=True,
            )

        api_log = self.logs_dir / "api.log"
        api_fh = api_log.open("w", encoding="utf-8")
        self.api_proc = subprocess.Popen(
            [
                str(self.python_bin),
                "-m",
                "uvicorn",
                "ontofoundry_api.main:app",
                "--host",
                "0.0.0.0",
                "--port",
                str(self.args.api_port),
            ],
            cwd=self.run_dir,
            env=run_env,
            stdin=subprocess.DEVNULL,
            stdout=api_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        api_url = f"http://127.0.0.1:{self.args.api_port}"
        for _ in range(60):
            if self.api_proc.poll() is not None:
                raise RuntimeError(f"OntoFoundry API exited early (code {self.api_proc.returncode}); see {api_log}")
            try:
                with urllib.request.urlopen(f"{api_url}/healthz", timeout=5) as resp:
                    if resp.status == 200:
                        break
            except (urllib.error.URLError, OSError, TimeoutError):
                time.sleep(0.5)
        else:
            raise RuntimeError(f"OntoFoundry API on :{self.args.api_port} did not become healthy")

        # Verify container -> host.docker.internal reachability
        cb = subprocess.run(
            [
                "docker",
                "exec",
                self.args.dataagent_container,
                "python3",
                "-c",
                f"import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:{self.args.api_port}/healthz', timeout=5).status)",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if cb.returncode != 0:
            raise RuntimeError(
                f"Container {self.args.dataagent_container} cannot reach host API: {cb.stderr.strip()}"
            )
        self.log("setup", f"Started isolated OntoFoundry API+Web on :{self.args.api_port} (LAN http://{self.lan_ip}:{self.args.api_port})")
        return api_url

    def _prepare_dataagent_for_modeling(self, api_url: str) -> dict[str, Any]:
        self.log("setup", "Installing ontology-modeling and semantic-grounding skills into eval volume")
        skill_info = self.da.install_skills(REPO_ROOT, self.run_dir, self.python_bin)
        self.log("setup", f"Skills ready: {skill_info['recognized_skills']} (restarted={skill_info['restarted_eval_container']})")

        tools = verify_modeling_mcp_tools(api_url=api_url, modeling_token=self.modeling_token)
        self.log("setup", f"Verified /api/v1/mcp/modeling locally: {len(tools)} tools")

        modeling_mcp_id = "ontofoundry-modeling-fullflow"
        det = self.da.upsert_http_mcp_server(
            server_id=modeling_mcp_id,
            name="OntoFoundry Modeling (Fullflow E2E)",
            url=f"http://host.docker.internal:{self.args.api_port}/api/v1/mcp/modeling",
            headers={"Authorization": f"Bearer {self.modeling_token}"},
            description="Full-flow E2E isolated modeling MCP endpoint",
        )
        detected_tools = set(det.get("tool_names") or [])
        if det.get("status") not in {"ok", "healthy", "success", "verified"} and len(detected_tools) != 8:
            raise RuntimeError(f"Modeling MCP detection failed in DataAgent: {det}")
        if detected_tools and detected_tools != MODELING_EXPECTED_TOOLS:
            raise RuntimeError(f"Modeling MCP tool mismatch in DataAgent: {sorted(detected_tools)}")
        self.log("setup", f"Registered modeling MCP `{modeling_mcp_id}` ({det.get('tool_count')} tools)")

        modeling_prompt = parse_agent_system_prompt(
            REPO_ROOT / "integrations" / "dataagent" / "agents" / "agent_ontofoundry.md"
        )
        pub_modeling = self.da.sync_and_publish_agent(
            agent_id=self.modeling_agent_id,
            name="agent_ontofoundry",
            system_prompt=modeling_prompt,
            skill_folders=["ontology-modeling"],
            mcp_server_ids=[modeling_mcp_id],
            max_turns=80,
            plan_timeout_action="park",
            sandbox_tools=MODELING_SANDBOX_TOOLS,
        )
        self.log("setup", f"Synced & published agent_ontofoundry ({self.modeling_agent_id}, rev={pub_modeling['revision']})")
        return {"skills": skill_info, "modeling_mcp": det, "modeling_agent": pub_modeling}

    def _run_step7_qa(
        self,
        *,
        api_url: str,
        workspace_id: str,
        expected_version_id: str,
        expected_version_number: int,
    ) -> dict[str, Any]:
        assert self.fixture is not None
        started = time.monotonic()
        self.log("step7", f"Preparing QA MCP for workspace {workspace_id} and read-only Doris MCP")

        rejected, reject_code = verify_mcp_modeling_rejected_on_readonly(
            api_url=api_url,
            workspace_id=workspace_id,
            modeling_token=self.modeling_token,
        )
        if not rejected:
            raise RuntimeError(
                f"Expected modeling token to be rejected (401) on read-only QA MCP, got HTTP {reject_code}"
            )

        qa_mcp_id = "ontofoundry-qa-fullflow"
        qa_det = self.da.upsert_http_mcp_server(
            server_id=qa_mcp_id,
            name="OntoFoundry QA Readonly (Fullflow E2E)",
            url=f"http://host.docker.internal:{self.args.api_port}/api/v1/workspaces/{workspace_id}/mcp",
            headers={"Authorization": f"Bearer {self.readonly_mcp_token}"},
            description="Full-flow E2E isolated read-only published ontology MCP",
        )
        qa_tools = set(qa_det.get("tool_names") or [])
        if qa_tools and not QA_EXPECTED_TOOLS.issubset(qa_tools):
            raise RuntimeError(f"QA OntoFoundry MCP missing expected tools: {sorted(qa_tools)}")

        doris_mcp_id = "fullflow-doris-readonly"
        doris_det = self.da.upsert_http_mcp_server(
            server_id=doris_mcp_id,
            name="OpenDataWorks Readonly Doris (Fullflow E2E)",
            url=f"http://host.docker.internal:{self.args.doris_mcp_port}/mcp",
            headers={"Authorization": f"Bearer {self.doris_mcp_token}"},
            description="Full-flow E2E isolated read-only Doris SQL query MCP (odw_query_readonly)",
        )
        if "odw_query_readonly" not in set(doris_det.get("tool_names") or []):
            raise RuntimeError(f"Read-only Doris MCP detection did not expose odw_query_readonly: {doris_det}")

        qa_prompt = parse_agent_system_prompt(
            REPO_ROOT / "integrations" / "dataagent" / "agents" / "agent_ontofoundry_qa.md"
        )
        self.da.sync_and_publish_agent(
            agent_id=self.qa_agent_id,
            name="agent_ontofoundry_qa",
            system_prompt=qa_prompt,
            skill_folders=["semantic-grounding"],
            mcp_server_ids=[qa_mcp_id, doris_mcp_id],
            max_turns=40,
            plan_timeout_action="park",
        )
        self.log("step7", "Synced & published agent_ontofoundry_qa; asking QA question via DataAgent")

        question = (
            f"请查询「{QA_STORE_NAME}」的有效订单总额是多少元？"
            "请基于刚发布的本体，先用 resolve_entity 确认门店，再查询数据。"
            "回答时单独写一行「有效订单总额：<金额> 元」，随后说明口径。"
        )
        qa_res = self.da.run_qa_question(
            qa_agent_id=self.qa_agent_id,
            question=question,
            timeout_seconds=600,
            model_selection=self.model_selection,
        )
        (self.transcripts_dir / "step7-qa.json").write_text(
            json.dumps(qa_res, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        answer = qa_res.get("answer_text") or ""
        doris_query_count = len(self.doris_mcp.query_log) if self.doris_mcp else 0
        qa_checks = verify_qa_transcript(
            qa_res=qa_res,
            expected_amount=QA_EXPECTED_ORDER_TOTAL,
            expected_version_id=expected_version_id,
            expected_version_number=expected_version_number,
            expected_entity_identifier=QA_STORE_ID,
            doris_query_log_count=doris_query_count,
        )
        duration_s = round(time.monotonic() - started, 2)
        notes = (
            f"status={qa_checks['task_status']} (ok={qa_checks['task_succeeded']}), "
            f"version_ok={qa_checks['version_matched']} (expected=v{expected_version_number}, got={qa_checks['observed_version_numbers']}), "
            f"resolve_entity_ok={qa_checks['resolve_entity_succeeded']} (matched={qa_checks['resolve_entity_matched']}, errors={qa_checks['resolve_entity_errors']}), "
            f"doris_ok={qa_checks['doris_query_succeeded']} (queries={doris_query_count}), "
            f"amount_ok={qa_checks['exact_amount_matched']} (expected={QA_EXPECTED_ORDER_TOTAL}), "
            f"modeling_token_rejected_401={rejected}"
        )
        self.log(
            "step7",
            f"QA finished ({duration_s}s, turns={qa_res['turns']}, passed={qa_checks['passed']})",
        )
        return {
            "step": 7,
            "name": "问数（agent_ontofoundry_qa）",
            "status": "passed" if qa_checks["passed"] else "failed",
            "duration_seconds": duration_s,
            "model_turns": qa_res["turns"],
            "screenshots": [],
            "notes": notes,
            "details": {
                "question": question,
                "expected_amount": QA_EXPECTED_ORDER_TOTAL,
                "modeling_token_rejected_401": rejected,
                "checks": qa_checks,
                "topic_id": qa_res["topic_id"],
                "task_id": qa_res["task_id"],
                "answer_excerpt": answer[:500],
            },
        }

    def _collect_modeling_transcripts(self, browser_result: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Pull raw DataAgent transcripts for modeling topics created during Playwright steps."""
        collected: dict[str, Any] = {}
        raw_transcripts: dict[str, Any] = {}
        topic_ids: dict[str, str] = {}
        if browser_result.get("main_topic_id"):
            topic_ids["main_modeling"] = str(browser_result["main_topic_id"])
        if browser_result.get("session_a_topic_id"):
            topic_ids["session_a_modeling"] = str(browser_result["session_a_topic_id"])
        if browser_result.get("lan_topic_id"):
            topic_ids["lan_modeling"] = str(browser_result["lan_topic_id"])

        for label, tid in topic_ids.items():
            try:
                tel = self.da.fetch_topic_telemetry(tid, user_id=self.admin_username)
                (self.transcripts_dir / f"{label}-{tid}.json").write_text(
                    json.dumps(tel, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                raw_transcripts[label] = tel
                collected[label] = {
                    "topic_id": tid,
                    "turns": tel["turns"],
                    "per_user_turn_counts": tel["per_user_turn_counts"],
                }
            except (RuntimeError, urllib.error.URLError, OSError, TimeoutError) as exc:
                self.log("report", f"Could not fetch transcript for {label} ({tid}): {exc}")
        return collected, raw_transcripts

    def _write_reports(
        self,
        *,
        steps: list[dict[str, Any]],
        transcripts_summary: dict[str, Any],
        overall_passed: bool,
        total_duration_s: float,
    ) -> Path:
        report_data = {
            "run_id": self.run_id,
            "timestamp_utc": now_utc().isoformat(),
            "overall_passed": overall_passed,
            "total_duration_seconds": total_duration_s,
            "api_port": self.args.api_port,
            "lan_ip": self.lan_ip,
            "dataagent_url": self.args.dataagent_url,
            "dataagent_model_selection": self.model_selection,
            "fictional_schema": self.fixture.schema if self.fixture else None,
            "transcripts_summary": transcripts_summary,
            "steps": steps,
        }
        (self.run_dir / "report.json").write_text(
            json.dumps(report_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        lines = [
            f"# OntoFoundry 全流程端到端测试报告（{self.run_id}）",
            "",
            f"- 时间（UTC）：`{report_data['timestamp_utc']}`",
            f"- 总结论：**{'通过' if overall_passed else '失败'}**（总耗时 `{total_duration_s}s`）",
            f"- 临时平台端口：`:{self.args.api_port}`（局域网 IP：`{self.lan_ip}`）",
            f"- DataAgent 评估实例：`{self.args.dataagent_url}`",
            *(
                [f"- DataAgent 模型：`{self.model_selection[1]}`（供应商 `{self.model_selection[0]}`）"]
                if self.model_selection else []
            ),
            f"- 虚构 Doris 临时库：`{self.fixture.schema if self.fixture else 'N/A'}`（结束后已清理）",
            f"- 产物目录：`{self.run_dir}`",
            "",
            "## 每步结果",
            "",
            "| 步骤 | 名称 | 状态 | 耗时 (s) | 模型回合数 | 截图数 | 说明 |",
            "| --- | --- | --- | ---: | ---: | ---: | --- |",
        ]
        for s in sorted(steps, key=lambda x: x["step"]):
            status_cn = "通过" if s["status"] == "passed" else "失败" if s["status"] == "failed" else s["status"]
            turns_str = str(s["model_turns"]) if s.get("model_turns") is not None else "—"
            shots = s.get("screenshots") or []
            note = re.sub(r"\x1b\[[0-9;]*m", "", str(s.get("notes") or "")).replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| {s['step']} | {s['name']} | {status_cn} | {s['duration_seconds']} | {turns_str} | {len(shots)} | {note} |"
            )

        card_steps = [s for s in steps if (s.get("details") or {}).get("question_cards")]
        if card_steps:
            lines.extend(["", "## 提问卡作答", ""])
            for step in sorted(card_steps, key=lambda s: s["step"]):
                for index, card in enumerate(step["details"]["question_cards"], start=1):
                    status = "已作答" if card["status"] == "answered" else "阻塞"
                    lines.append(f"- 步骤 {step['step']}，卡片 {index}，{status}")
                    for decision in card["questions"]:
                        question = " ".join(decision["question"].split())
                        chosen = decision["chosen"] or "未提交"
                        reason = " ".join(decision["reason"].split())
                        lines.append(f"  - {question} → {chosen}。{reason}")

        lines.extend(["", "## 截图清单", ""])
        for s in sorted(steps, key=lambda x: x["step"]):
            for shot in s.get("screenshots") or []:
                lines.append(f"- Step {s['step']}: `{shot}`")

        report_md = self.run_dir / "report.md"
        report_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return report_md

    def cleanup(self) -> None:
        if self.args.keep_env:
            self.log("cleanup", "keep_env=True; skipping cleanup")
            return
        if self.doris_mcp is not None:
            with suppress(Exception):
                self.doris_mcp.stop()
        if self.api_proc is not None and self.api_proc.poll() is None:
            try:
                os.killpg(self.api_proc.pid, signal.SIGTERM)
                self.api_proc.wait(timeout=10)
            except (OSError, subprocess.SubprocessError):
                with suppress(OSError):
                    os.killpg(self.api_proc.pid, signal.SIGKILL)
        if self.pg_container:
            subprocess.run(["docker", "rm", "-f", self.pg_container], capture_output=True, check=False)
        if self.fixture is not None:
            cleanup_retail_fixture(self.doris, self.fixture)
        self.log("cleanup", "Cleaned up isolated API, read-only Doris MCP, Postgres, Doris RO user & fictional schema")

    def run(self) -> int:
        started = time.monotonic()
        self._validate_ports()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.run_dir, 0o700)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self.transcripts_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        self.log("start", f"Starting full-flow E2E run_id={self.run_id} (artifacts: {self.run_dir})")
        try:
            # 1. Verify Doris & DataAgent eval health
            doris_health = self.doris.verify_alive()
            if not doris_health.get("backend_alive"):
                raise RuntimeError("Doris BE is not alive (`SHOW BACKENDS` Alive != true)")
            self.da.wait_healthy(timeout_seconds=30)
            if self.args.dataagent_model is not None:
                provider_id = self.da.require_default_model(self.args.dataagent_model)
                self.model_selection = (provider_id, self.args.dataagent_model)
                self.log("setup", f"Using DataAgent model {self.args.dataagent_model} with provider {provider_id}")
            self.modeling_agent_id = self.da.find_agent_id("agent_ontofoundry")
            self.qa_agent_id = self.da.find_agent_id("agent_ontofoundry_qa")

            # 2. Create fictional Doris database + rows + read-only user
            self.fixture = create_retail_fixture(self.doris)
            self.log("setup", f"Created fictional Doris schema `{self.fixture.schema}` with {len(self.fixture.tables)} tables")

            # 3. Start read-only Doris MCP server for Step 7
            self.doris_mcp = DorisReadonlyMcpServer(
                listen_port=self.args.doris_mcp_port,
                doris_host=self.args.doris_host,
                doris_port=self.args.doris_port,
                doris_user=self.fixture.ro_user,
                doris_password=self.fixture.ro_password,
                allowed_schema=self.fixture.schema,
                auth_token=self.doris_mcp_token,
            )
            self.doris_mcp.start()
            self.log("setup", f"Started isolated read-only Doris MCP on :{self.args.doris_mcp_port}")

            # 4. Build frontend & start disposable Postgres + isolated API
            web_dist = self._build_frontend_if_needed()
            pg_url = self._start_postgres()
            auth_config_path = self._write_temp_auth_config()
            api_url = self._start_api(pg_url, web_dist, auth_config_path)

            # 5. Prepare DataAgent eval instance (skills + Modeling MCP + agent_ontofoundry)
            self._prepare_dataagent_for_modeling(api_url)

            # 6. Write business spec markdown & Playwright runtime config (0600, never in repo)
            spec_md_path = self.run_dir / "starsail_retail_business.md"
            spec_markdown = build_business_spec_markdown(self.fixture.schema)
            spec_md_path.write_text(spec_markdown, encoding="utf-8")
            mat_line_start, mat_line_end = find_material_only_line_range(spec_markdown)
            browser_result_path = self.run_dir / "browser-steps.json"
            pw_config_path = self.run_dir / "runtime-config.json"
            pw_config = {
                "run_id": self.run_id,
                "base_url": api_url,
                "lan_url": f"http://{self.lan_ip}:{self.args.api_port}",
                "admin_username": self.admin_username,
                "admin_password": self.admin_password,
                "doris_host": self.args.doris_host,
                "doris_port": self.args.doris_port,
                "doris_schema": self.fixture.schema,
                "doris_ro_user": self.fixture.ro_user,
                "doris_ro_password": self.fixture.ro_password,
                "expected_tables": list(self.fixture.tables),
                "sample_instance_markers": {k: list(v) for k, v in SAMPLE_INSTANCE_MARKERS.items()},
                "business_spec_path": str(spec_md_path),
                "material_only_metric_name": MATERIAL_ONLY_METRIC_NAME,
                "material_only_metric_title": MATERIAL_ONLY_METRIC_TITLE,
                "material_only_line_start": mat_line_start,
                "material_only_line_end": mat_line_end,
                "screenshots_dir": str(self.screenshots_dir),
                "result_path": str(browser_result_path),
                "modeling_timeout_ms": self.args.modeling_timeout_seconds * 1000,
            }
            pw_config_path.write_text(json.dumps(pw_config, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(pw_config_path, 0o600)

            # 7. Run Playwright browser flow (Steps 1-6 + Step 8)
            self.log("playwright", "Running Playwright full-flow test (Steps 1-6 and Step 8)")
            pw_log = self.logs_dir / "playwright.log"
            pw_env = {
                **os.environ,
                "FULLFLOW_CONFIG_FILE": str(pw_config_path),
            }
            with pw_log.open("w", encoding="utf-8") as out:
                pw_proc = subprocess.run(
                    [
                        "npx",
                        "playwright",
                        "test",
                        "-c",
                        "e2e/fullflow/playwright.config.ts",
                    ],
                    cwd=REPO_ROOT / "apps" / "web",
                    env=pw_env,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            self.log("playwright", f"Playwright exited with code {pw_proc.returncode} (log: {pw_log})")

            browser_result: dict[str, Any] = {}
            if browser_result_path.is_file():
                browser_result = json.loads(browser_result_path.read_text(encoding="utf-8"))

            steps: list[dict[str, Any]] = list(browser_result.get("steps") or [])
            transcripts_summary, raw_transcripts = self._collect_modeling_transcripts(browser_result)

            # Verify read_material was successfully called in Step 2 (Review #5)
            main_raw = raw_transcripts.get("main_modeling")
            expected_mat_id = browser_result.get("material_id")
            read_mat_check = (
                verify_read_material_called(
                    main_raw["messages"],
                    expected_material_id=str(expected_mat_id),
                )
                if main_raw and expected_mat_id
                else {"ok": False, "total_calls": 0, "successful_calls": 0, "line_ranges": []}
            )

            # Annotate modeling steps with model turn counts from DataAgent transcripts
            main_turns = (transcripts_summary.get("main_modeling") or {}).get("per_user_turn_counts") or []
            # User prompts in main session:
            # prompt 0 -> Step 2 (modeling), prompt 1 -> Step 3 fix (if any) OR Step 4 (auto-write)
            had_step3_fix = bool(browser_result.get("step3_fix_ran"))
            for step in steps:
                if step["step"] == 2:
                    if len(main_turns) >= 1:
                        step["model_turns"] = main_turns[0]
                    step.setdefault("details", {})["read_material_check"] = read_mat_check
                    # Shows whether the sandbox_tools restriction held for the modeling agent.
                    step["details"]["sandbox_tool_calls"] = sorted(
                        {c["tool_name"] for c in extract_tool_calls(main_raw["messages"])}
                        & {"bash", "read", "write", "edit", "ls", "find", "grep"}
                    ) if main_raw else []
                    step["notes"] = (
                        f"{step.get('notes', '')}, read_material_ok={read_mat_check['ok']}"
                        f" (calls={read_mat_check['successful_calls']})"
                    )
                    if step["status"] == "passed" and not read_mat_check["ok"]:
                        step["status"] = "failed"
                        step["notes"] += " | FAILED: read_material was not called successfully for uploaded material"
                elif step["step"] == 3 and had_step3_fix and len(main_turns) >= 2:
                    step["model_turns"] = main_turns[1]
                elif step["step"] == 4:
                    idx = 2 if had_step3_fix else 1
                    if len(main_turns) > idx:
                        step["model_turns"] = main_turns[idx]
                elif step["step"] == 8:
                    sa_turns = (transcripts_summary.get("session_a_modeling") or {}).get("turns") or 0
                    lan_turns = (transcripts_summary.get("lan_modeling") or {}).get("turns") or 0
                    if sa_turns or lan_turns:
                        step["model_turns"] = sa_turns + lan_turns

            # 8. Run Step 7 (QA via DataAgent agent_ontofoundry_qa) if workspace was published
            workspace_id = browser_result.get("workspace_id")
            step5_passed = any(s.get("step") == 5 and s.get("status") == "passed" for s in steps)
            latest_ver_id = browser_result.get("latest_published_version_id")
            latest_ver_num = browser_result.get("latest_published_version_number")
            if workspace_id and step5_passed and latest_ver_id and isinstance(latest_ver_num, int):
                try:
                    step7 = self._run_step7_qa(
                        api_url=api_url,
                        workspace_id=str(workspace_id),
                        expected_version_id=str(latest_ver_id),
                        expected_version_number=latest_ver_num,
                    )
                except (RuntimeError, TimeoutError, urllib.error.URLError, OSError, ValueError) as exc:
                    step7 = {
                        "step": 7,
                        "name": "问数（agent_ontofoundry_qa）",
                        "status": "failed",
                        "duration_seconds": 0,
                        "model_turns": None,
                        "screenshots": [],
                        "notes": f"Step 7 exception: {type(exc).__name__}: {exc}",
                    }
            else:
                step7 = {
                    "step": 7,
                    "name": "问数（agent_ontofoundry_qa）",
                    "status": "skipped",
                    "duration_seconds": 0,
                    "model_turns": None,
                    "screenshots": [],
                    "notes": "Skipped because the browser did not verify a published workspace and version",
                }
            steps.append(step7)

            total_duration_s = round(time.monotonic() - started, 2)
            expected_steps = {1, 2, 3, 4, 5, 6, 7, 8}
            by_step = {s["step"]: s for s in steps}
            overall_passed = (
                pw_proc.returncode == 0
                and expected_steps.issubset(by_step.keys())
                and all(by_step[n]["status"] == "passed" for n in expected_steps)
            )
            report_md = self._write_reports(
                steps=steps,
                transcripts_summary=transcripts_summary,
                overall_passed=overall_passed,
                total_duration_s=total_duration_s,
            )
            self.log("done", f"Report written to {report_md} (overall_passed={overall_passed})")
            return 0 if overall_passed else 1
        finally:
            self.cleanup()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run isolated OntoFoundry full-flow E2E test (Frontend + Backend + DataAgent)."
    )
    parser.add_argument("--api-port", type=int, default=18060, help="Isolated OntoFoundry API+Web port (default 18060)")
    parser.add_argument("--postgres-port", type=int, default=15432, help="Disposable PostgreSQL port (default 15432)")
    parser.add_argument("--doris-mcp-port", type=int, default=18061, help="Isolated read-only Doris MCP port (default 18061)")
    parser.add_argument("--postgres-image", default="postgres:17-alpine")
    parser.add_argument("--dataagent-url", default="http://127.0.0.1:8902")
    parser.add_argument("--dataagent-container", default="dataagent-backend-eval")
    parser.add_argument(
        "--dataagent-model",
        help="Use this model for QA and check that browser modeling will use it as the eval default",
    )
    parser.add_argument("--doris-host", default="127.0.0.1")
    parser.add_argument("--doris-port", type=int, default=9030)
    parser.add_argument("--doris-root-user", default="root")
    parser.add_argument("--doris-root-password", default="")
    parser.add_argument("--doris-sql-container", default="dataagent-mysql")
    parser.add_argument("--doris-sql-host", default="host.docker.internal")
    parser.add_argument("--lan-ip", default=None, help="Override detected LAN IPv4 address for Step 8")
    parser.add_argument("--python-bin", default=None, help="Override Python interpreter path")
    parser.add_argument("--modeling-timeout-seconds", type=int, default=1200, help="Timeout for Step 2 modeling run (default 1200s)")
    parser.add_argument("--skip-build", action="store_true", help="Reuse existing apps/web/dist without running npm build")
    parser.add_argument("--keep-env", action="store_true", help="Keep temporary containers/processes after run for debugging")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return FullflowOrchestrator(args).run()


if __name__ == "__main__":
    raise SystemExit(main())
