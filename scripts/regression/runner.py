"""One-command fixed regression runner for OntoFoundry (v0.6.0 legacy & simplified MCP).

Orchestrates:
1. Optional isolated PostgreSQL container + isolated OntoFoundry API server (from a git ref
   worktree or local checkout) on a dedicated port (never :8900).
2. Local Doris health check, isolated read-only Doris user, and fictional synthetic schema
   (`of_reg_synth`) for the 5 targeted cases.
3. Full 164-table simulation case (`arch164`, configured via env/CLI) + 5 targeted cases:
   - `pure_qa`: diagnostic Q&A with zero writes
   - `edit_single_description`: edit one object description only
   - `olap_no_pk`: Doris DUPLICATE KEY OLAP table without DDL primary key
   - `doris_v2_v3_types`: Doris v2/v3 physical types (`DATEV2`, `DATETIMEV2`, `DECIMALV3`, `LARGEINT`, `STRING`)
   - `beyond_truncation`: table positioned beyond the legacy 6 KB table-summary cutoff
4. Sanitized JSON + Markdown reporting and automatic teardown of temporary resources.
"""

from __future__ import annotations

import datetime
import http.client
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from uuid import uuid4

from .config import CASE_FREE_TEXT_REPLIES, CASE_QUESTION_REPLIES, RegressionConfig
from .doris_fixtures import (
    BEYOND_TRUNCATION_TABLE,
    DELIVERY_TICKET_TABLE,
    DORIS_V2_V3_TABLE,
    OLAP_NO_PK_TABLE,
    DorisClient,
)
from .metrics import (
    compute_import_and_agent_metrics,
    compute_live_write_duration,
    evaluate_doris_v2_v3_types,
    evaluate_edit_single_description,
    evaluate_olap_no_pk,
    extract_event_write_durations,
    extract_ontology_metrics,
    load_fixed_checklist,
    merge_conversation_metrics,
    parse_api_log_write_durations,
    parse_conversation_metrics,
    render_markdown_report,
    sanitize_data,
    select_max_write_duration,
    summarize_report,
)

APPROVE_TEXT = "可以，按计划继续。"
EXPECTED_EDITED_DESCRIPTION = "记录研发交付过程中的变更工单与审批流转状态"
# Matches OssieAdapter.file_extensions in ontofoundry_api/adapters/ossie/importer.py.
SUPPORTED_OSSIE_EXTENSIONS: tuple[str, ...] = (".ossie.zip", ".zip", ".ossie.json", ".json")
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_RECOMMENDATION_SUFFIX = re.compile(r"\s*[（(](推荐|recommended)[）)]\s*$", re.IGNORECASE)


_FREE_TEXT_FLAG_KEYS: tuple[str, ...] = (
    "allow_other",
    "allowOther",
    "allow_free_text",
    "allowFreeText",
    "free_text",
    "freeText",
    "allow_custom",
    "allowCustom",
)


def _supports_free_text(node: dict[str, Any] | None) -> bool:
    """DataAgent question_request cards accept free text (`other`) unless explicitly disabled."""
    if not isinstance(node, dict):
        return True
    for key in _FREE_TEXT_FLAG_KEYS:
        if node.get(key) is False:
            return False
    return True


def _match_question_replies(
    case_name: str,
    questions: list[dict[str, Any]],
    *,
    allow_free_text: bool = True,
) -> list[dict[str, Any]]:
    replies = CASE_QUESTION_REPLIES[case_name]
    free_reply = CASE_FREE_TEXT_REPLIES.get(case_name)
    decisions = []
    for question in questions:
        header = question.get("header") or ""
        prompt = question.get("question") or ""
        labels = [option.get("label", "") for option in question.get("options") or []]
        # An explicit header scopes the decision even when the body mentions
        # another policy topic. Overlapping topics cannot pick an option.
        applicable = [reply for reply in replies if reply.topic == header.strip()]
        if not applicable:
            applicable = [reply for reply in replies if reply.topic in header or reply.topic in prompt]
        topics = list(dict.fromkeys(reply.topic for reply in applicable))
        matches = [
            (reply, label)
            for reply in applicable
            for label in labels
            if len(topics) == 1 and _RECOMMENDATION_SUFFIX.sub("", label).strip() == reply.label
        ]
        fallback_topic = "、".join(topics) or "未预设问题"
        if prompt and len(matches) == 1:
            reply, label = matches[0]
            decisions.append({
                "question": prompt,
                "header": header,
                "topic": reply.topic,
                "chosen": label,
                "other": "",
                "source": "option_match",
                "reply_text": label,
                "reason": reply.reason,
            })
        elif prompt and len(matches) == 0 and allow_free_text and _supports_free_text(question) and free_reply is not None:
            decisions.append({
                "question": prompt,
                "header": header,
                "topic": fallback_topic,
                "chosen": None,
                "other": free_reply.text,
                "source": "free_text_fallback",
                "reply_text": free_reply.text,
                "reason": free_reply.reason,
            })
        else:
            if len(matches) > 1:
                reason = "预设答复匹配到多个选项。"
            elif len(topics) > 1:
                reason = "问题涉及多个预设主题，无法唯一确定选项。"
            elif not (allow_free_text and _supports_free_text(question)):
                reason = "未找到符合预设答复的选项，且卡片不支持自由作答。"
            elif free_reply is None:
                reason = "未找到符合预设答复的选项，且该用例未配置自由文字答复。"
            else:
                reason = "未找到符合预设答复的选项。"
            decisions.append({
                "question": prompt,
                "header": header,
                "topic": fallback_topic,
                "chosen": None,
                "other": "",
                "source": "blocked",
                "reply_text": None,
                "reason": reason,
            })
    return decisions


def now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def now_iso() -> str:
    return now_utc().isoformat()


class ApiClient:
    """Minimal stdlib HTTP client for OntoFoundry and DataAgent preflight calls."""

    def __init__(self, base_url: str, *, default_headers: dict[str, str] | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.default_headers = dict(default_headers or {})

    def request(
        self,
        path: str,
        *,
        body: Any = None,
        raw: bytes | None = None,
        method: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 180,
    ) -> Any:
        payload = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        merged_headers = {"Content-Type": "application/json", **self.default_headers, **(headers or {})}
        req = urllib.request.Request(
            self.base_url + path,
            data=payload,
            headers=merged_headers,
            method=method or ("POST" if payload is not None else "GET"),
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read().decode("utf-8")
                return json.loads(data) if data else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:1200]
            raise ApiHttpError(exc.code, path, detail) from None


class ApiHttpError(RuntimeError):
    def __init__(self, status_code: int, path: str, detail: str) -> None:
        super().__init__(f"HTTP {status_code} {path}: {detail}")
        self.status_code = status_code
        self.path = path
        self.detail = detail


def _classify_error_code(exc: Exception) -> str:
    """Map an exception to a strictly whitelisted short code safe for public reports."""
    if isinstance(exc, ApiHttpError):
        return f"HTTP_{exc.status_code}"
    if isinstance(exc, TimeoutError):
        return "TIMEOUT"
    if isinstance(exc, urllib.error.URLError):
        return "CONNECTION_ERROR"
    if isinstance(exc, json.JSONDecodeError):
        return "JSON_DECODE_ERROR"
    if isinstance(exc, FileNotFoundError):
        return "FILE_NOT_FOUND"
    if isinstance(exc, ValueError):
        return "VALUE_ERROR"
    if isinstance(exc, KeyError):
        return "KEY_ERROR"
    if isinstance(exc, RuntimeError):
        return "RUNTIME_ERROR"
    if isinstance(exc, OSError):
        return "OS_ERROR"
    return "UNHANDLED_EXCEPTION"


def detect_api_mode(api: ApiClient) -> str:
    """Detect whether the running OntoFoundry API is `simplified` (MCP) or `legacy` (v0.6.0)."""
    spec = api.request("/openapi.json", timeout=30)
    paths = set((spec or {}).get("paths") or {})
    if any(p.rstrip("/").endswith("/mcp/modeling") for p in paths):
        return "simplified"
    if any("proposal-batches" in p for p in paths):
        return "legacy"
    return "simplified"


class IsolatedRuntime:
    """Manages temporary Postgres container, git worktree, API process, and Doris user."""

    def __init__(self, cfg: RegressionConfig, doris: DorisClient, log_fn) -> None:
        self.cfg = cfg
        self.doris = doris
        self.log = log_fn
        self.pg_container: str | None = None
        self.api_proc: subprocess.Popen[bytes] | None = None
        self.api_log_path: Path | None = None
        self.temp_worktree: Path | None = None
        self.ro_user: str | None = None
        self.ro_password: str | None = None
        self.ro_grants: str | None = None
        self.synthetic_created = False
        self.commit: str = "unknown"
        self.alembic_version: str | None = None

    def start(self) -> tuple[str, dict[str, Any]]:
        assert self.cfg.private_dir is not None
        assert self.cfg.synthetic_schema is not None
        self.cfg.private_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.cfg.private_dir, 0o700)

        raw_meta: dict[str, Any] = {}

        # 1. Verify Doris BE alive
        doris_health = self.doris.verify_alive()
        raw_meta["doris"] = doris_health
        if not doris_health["backend_alive"]:
            raise RuntimeError(
                "Doris BE is not alive (`SHOW BACKENDS` did not report Alive: true). "
                "Start the local Doris containers first."
            )

        # 2. Setup fictional synthetic schema if any targeted case is requested
        targeted_requested = any(c != "arch164" for c in self.cfg.cases)
        need_filler = "beyond_truncation" in self.cfg.cases and not self.cfg.doris_schemas
        if targeted_requested:
            filler_n = self.cfg.synthetic_filler_count if need_filler else 0
            synth_tables = self.doris.setup_synthetic_schema(self.cfg.synthetic_schema, filler_count=filler_n)
            self.synthetic_created = True
            raw_meta["synthetic_schema"] = self.cfg.synthetic_schema
            raw_meta["synthetic_table_count"] = len(synth_tables)
            self.log("setup", f"Created synthetic Doris schema ({len(synth_tables)} tables)")

        # 3. Create explicitly read-only Doris user covering configured + synthetic schemas
        grant_schemas = list(self.cfg.doris_schemas)
        if self.synthetic_created and self.cfg.synthetic_schema not in grant_schemas:
            grant_schemas.append(self.cfg.synthetic_schema)
        if not grant_schemas:
            raise RuntimeError("No Doris schemas available (neither REGRESSION_DORIS_SCHEMAS nor synthetic schema).")
        self.ro_user = f"of_reg_{secrets.token_hex(4)}"
        self.ro_password = secrets.token_hex(16)
        grants_out = self.doris.create_readonly_user(self.ro_user, self.ro_password, tuple(grant_schemas))
        self.ro_grants = grants_out
        raw_meta["doris_ro_user"] = self.ro_user
        raw_meta["doris_ro_grants"] = grants_out
        raw_meta["doris_schema_count"] = len(grant_schemas)
        raw_meta["external_schema_count"] = len(self.cfg.doris_schemas)
        self.log("setup", f"Created read-only Doris user covering {len(grant_schemas)} schema(s)")

        # 4. External API URL vs isolated local API
        if self.cfg.api_url:
            raw_meta["api_url"] = self.cfg.api_url
            self.commit = self._git_rev(self.cfg.repo_path)
            raw_meta["commit"] = self.commit
            self._save_private_setup(raw_meta)
            return self.cfg.api_url, self._sanitize_setup(raw_meta, external_api=True)

        code_root = self.cfg.repo_path
        if self.cfg.git_ref:
            self.temp_worktree = self.cfg.private_dir / "repo-worktree"
            if self.temp_worktree.exists():
                subprocess.run(
                    ["git", "-C", str(self.cfg.repo_path), "worktree", "remove", "--force", str(self.temp_worktree)],
                    check=False,
                    capture_output=True,
                )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.cfg.repo_path),
                    "worktree",
                    "add",
                    "--detach",
                    str(self.temp_worktree),
                    self.cfg.git_ref,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            code_root = self.temp_worktree
            self.log("setup", f"Checked out isolated worktree at git ref `{self.cfg.git_ref}`")

        self.commit = self._git_rev(code_root)
        raw_meta["commit"] = self.commit
        raw_meta["git_ref"] = self.cfg.git_ref

        # 5. Disposable PostgreSQL container (if postgres_url not given)
        pg_url = self.cfg.postgres_url
        if not pg_url:
            self.pg_container = f"of-regression-pg-{secrets.token_hex(4)}"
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
                    "POSTGRES_USER=of_reg",
                    "-e",
                    f"POSTGRES_PASSWORD={pg_pass}",
                    "-e",
                    "POSTGRES_DB=of_reg",
                    "-p",
                    f"127.0.0.1:{self.cfg.postgres_port}:5432",
                    self.cfg.postgres_image,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            for _ in range(40):
                probe = subprocess.run(
                    ["docker", "exec", self.pg_container, "pg_isready", "-U", "of_reg", "-d", "of_reg"],
                    capture_output=True,
                    check=False,
                )
                if probe.returncode == 0:
                    break
                time.sleep(0.5)
            else:
                raise RuntimeError(f"Disposable Postgres container {self.pg_container} failed to become ready")
            pg_url = f"postgresql+psycopg://of_reg:{pg_pass}@127.0.0.1:{self.cfg.postgres_port}/of_reg"
            raw_meta["postgres_container"] = self.pg_container
            raw_meta["postgres_port"] = self.cfg.postgres_port
            self.log("setup", f"Started disposable Postgres container `{self.pg_container}` on :{self.cfg.postgres_port}")

        # 6. Run Alembic migrations
        run_env = {
            **os.environ,
            "ONTOFOUNDRY_DATABASE_URL": pg_url,
            "ONTOFOUNDRY_DATAAGENT_BASE_URL": self.cfg.dataagent_url,
            "ONTOFOUNDRY_DATAAGENT_API_PREFIX": "/api/v1/nl2sql",
            "ONTOFOUNDRY_DATAAGENT_WEBSITE_ID": self.cfg.dataagent_website_id,
            "ONTOFOUNDRY_SEED_DEMO": "false",
            "ONTOFOUNDRY_AUTH_MODE": "dev",
            "ONTOFOUNDRY_PUBLIC_BASE_URL": f"http://{self.cfg.public_api_host}:{self.cfg.api_port}",
            "ONTOFOUNDRY_DATA_DIR": str(self.cfg.private_dir / "platform-files"),
            "PYTHONPATH": str(code_root / "apps" / "api" / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if self.cfg.dataagent_agent_id:
            run_env["ONTOFOUNDRY_DATAAGENT_AGENT_ID"] = self.cfg.dataagent_agent_id
        if self.cfg.dataagent_access_key:
            run_env["ONTOFOUNDRY_DATAAGENT_ACCESS_KEY"] = self.cfg.dataagent_access_key
        if self.cfg.modeling_mcp_token:
            run_env["ONTOFOUNDRY_MODELING_MCP_TOKEN"] = self.cfg.modeling_mcp_token

        alembic_ini = code_root / "apps" / "api" / "src" / "ontofoundry_api" / "alembic.ini"
        mig_log = self.cfg.private_dir / "migration.log"
        with mig_log.open("w", encoding="utf-8") as out:
            subprocess.run(
                [str(self.cfg.python_bin), "-m", "alembic", "-c", str(alembic_ini), "upgrade", "head"],
                cwd=self.cfg.private_dir,
                env=run_env,
                stdout=out,
                stderr=subprocess.STDOUT,
                check=True,
            )
        if self.pg_container:
            ver = subprocess.check_output(
                [
                    "docker",
                    "exec",
                    self.pg_container,
                    "psql",
                    "-U",
                    "of_reg",
                    "-d",
                    "of_reg",
                    "-tAc",
                    "SELECT version_num FROM alembic_version;",
                ],
                text=True,
            ).strip()
            self.alembic_version = ver
            raw_meta["alembic_version"] = ver

        # 7. Launch uvicorn on isolated port
        self.api_log_path = self.cfg.private_dir / "api.log"
        api_log_handle = self.api_log_path.open("w", encoding="utf-8")
        self.api_proc = subprocess.Popen(
            [
                str(self.cfg.python_bin),
                "-m",
                "uvicorn",
                "ontofoundry_api.main:app",
                "--host",
                "0.0.0.0",
                "--port",
                str(self.cfg.api_port),
            ],
            cwd=self.cfg.private_dir,
            env=run_env,
            stdin=subprocess.DEVNULL,
            stdout=api_log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        api_url = f"http://127.0.0.1:{self.cfg.api_port}"
        probe_client = ApiClient(api_url)
        for _ in range(60):
            if self.api_proc.poll() is not None:
                raise RuntimeError(
                    f"Isolated OntoFoundry API exited early (code {self.api_proc.returncode}); "
                    f"see {self.api_log_path}"
                )
            try:
                probe_client.request("/healthz", timeout=5)
                break
            except (urllib.error.URLError, ApiHttpError, OSError, TimeoutError):
                time.sleep(0.5)
        else:
            raise RuntimeError(f"Isolated OntoFoundry API on :{self.cfg.api_port} failed to become healthy")

        raw_meta["api_url"] = api_url
        raw_meta["api_port"] = self.cfg.api_port
        self.log("setup", f"Started OntoFoundry API on :{self.cfg.api_port} (commit={self.commit[:12]}, alembic={self.alembic_version})")

        # 8. Verify container-to-host callback reachability if DataAgent runs in Docker
        if self.cfg.dataagent_container:
            cb_proc = subprocess.run(
                [
                    "docker",
                    "exec",
                    self.cfg.dataagent_container,
                    "python3",
                    "-c",
                    (
                        "import urllib.request; "
                        f"print(urllib.request.urlopen('http://{self.cfg.public_api_host}:{self.cfg.api_port}/healthz', timeout=5).status)"
                    ),
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            if cb_proc.returncode != 0:
                raise RuntimeError(
                    f"Container {self.cfg.dataagent_container} cannot reach callback "
                    f"http://{self.cfg.public_api_host}:{self.cfg.api_port}/healthz: {cb_proc.stderr.strip()}"
                )
            raw_meta["container_callback_status"] = int(cb_proc.stdout.strip())
        self._save_private_setup(raw_meta)
        return api_url, self._sanitize_setup(raw_meta, external_api=False)

    def _save_private_setup(self, raw_meta: dict[str, Any]) -> None:
        assert self.cfg.private_dir is not None
        (self.cfg.private_dir / "setup-raw.json").write_text(
            json.dumps(raw_meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    @staticmethod
    def _sanitize_setup(raw_meta: dict[str, Any], *, external_api: bool) -> dict[str, Any]:
        """Return strictly whitelisted setup metadata safe for the shareable report directory."""
        safe: dict[str, Any] = {
            "doris": raw_meta.get("doris"),
            "doris_schema_count": raw_meta.get("doris_schema_count", 0),
            "external_schema_count": raw_meta.get("external_schema_count", 0),
            "doris_ro_user_created": bool(raw_meta.get("doris_ro_user")),
            "external_api": external_api,
            "commit": raw_meta.get("commit"),
        }
        if "synthetic_table_count" in raw_meta:
            safe["synthetic_table_count"] = raw_meta["synthetic_table_count"]
        if "api_port" in raw_meta:
            safe["api_port"] = raw_meta["api_port"]
        if "postgres_port" in raw_meta:
            safe["postgres_port"] = raw_meta["postgres_port"]
        if "alembic_version" in raw_meta:
            safe["alembic_version"] = raw_meta["alembic_version"]
        if "container_callback_status" in raw_meta:
            safe["container_callback_status"] = raw_meta["container_callback_status"]
        return safe

    def stop(self) -> None:
        if self.cfg.keep_env:
            self.log("cleanup", "keep_env=True; skipping temporary resource teardown")
            return
        if self.api_proc is not None and self.api_proc.poll() is None:
            try:
                os.killpg(self.api_proc.pid, signal.SIGTERM)
                self.api_proc.wait(timeout=10)
            except (OSError, subprocess.SubprocessError):
                try:
                    os.killpg(self.api_proc.pid, signal.SIGKILL)
                except OSError as exc:
                    self.log("cleanup", f"Warning killing API process group: {exc}")
        if self.pg_container:
            subprocess.run(["docker", "rm", "-f", self.pg_container], capture_output=True, check=False)
        if self.ro_user:
            try:
                self.doris.drop_user(self.ro_user)
            except RuntimeError as exc:
                self.log("cleanup", f"Warning dropping Doris user ({_classify_error_code(exc)})", private_detail=str(exc))
        if self.synthetic_created and self.cfg.synthetic_schema:
            try:
                self.doris.drop_synthetic_schema(self.cfg.synthetic_schema)
            except RuntimeError as exc:
                self.log("cleanup", f"Warning dropping synthetic schema ({_classify_error_code(exc)})", private_detail=str(exc))
        if self.temp_worktree and self.temp_worktree.exists():
            subprocess.run(
                ["git", "-C", str(self.cfg.repo_path), "worktree", "remove", "--force", str(self.temp_worktree)],
                capture_output=True,
                check=False,
            )
            if self.temp_worktree.exists():
                shutil.rmtree(self.temp_worktree, ignore_errors=True)
        self.log("cleanup", "Temporary API, Postgres container, Doris RO user, synthetic schema, and worktree cleaned up")

    @staticmethod
    def _git_rev(path: Path) -> str:
        try:
            return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()
        except (OSError, subprocess.SubprocessError):
            return "unknown"


class RegressionRunner:
    """Executes all configured regression cases and builds sanitized reports."""

    def __init__(self, cfg: RegressionConfig) -> None:
        self.cfg = cfg
        self.doris = DorisClient(
            host=cfg.doris_host,
            port=cfg.doris_port,
            root_user=cfg.doris_root_user,
            root_password=cfg.doris_root_password,
            sql_container=cfg.doris_sql_container,
            sql_host=cfg.doris_sql_host,
        )

    def log(self, step: str, note: str, *, private_detail: str | None = None) -> None:
        ts = f"{now_utc():%Y-%m-%d %H:%M:%S}"
        public_line = f"{ts} [{step}] {note}"
        private_line = f"{public_line} | detail={private_detail}" if private_detail else public_line
        assert self.cfg.private_dir is not None
        self.cfg.private_dir.mkdir(parents=True, exist_ok=True)
        with (self.cfg.private_dir / "progress.log").open("a", encoding="utf-8") as fh:
            fh.write(private_line + "\n")
        print(public_line, flush=True)

    def _sensitive_tokens(self, runtime: IsolatedRuntime | None = None) -> tuple[str, ...]:
        tokens: list[str] = list(self.cfg.doris_schemas)
        if self.cfg.synthetic_schema:
            tokens.append(self.cfg.synthetic_schema)
        if self.cfg.material_path is not None:
            tokens.append(str(self.cfg.material_path))
            tokens.append(self.cfg.material_path.name)
        if self.cfg.arch164_checklist_path is not None:
            tokens.append(str(self.cfg.arch164_checklist_path))
            tokens.append(self.cfg.arch164_checklist_path.name)
        if self.cfg.env_file is not None:
            tokens.append(str(self.cfg.env_file))
        if self.cfg.private_dir is not None:
            tokens.append(str(self.cfg.private_dir))
        if self.cfg.output_dir is not None:
            tokens.append(str(self.cfg.output_dir))
        if runtime is not None:
            if runtime.ro_user:
                tokens.append(runtime.ro_user)
            if runtime.ro_password:
                tokens.append(runtime.ro_password)
            if runtime.ro_grants:
                tokens.append(runtime.ro_grants)
        return tuple(t for t in tokens if t)

    def _fetch_unpublished_changes(
        self,
        api: ApiClient,
        session_path: str,
        *,
        raw_prefix: str | None = None,
    ) -> tuple[int | None, bool, list[dict[str, Any]]]:
        """Fetch paginated `GET .../unpublished-changes` per Workstream A contract.

        Returns `(total_count, available, all_items)`. When the endpoint fails or is
        unavailable, returns `(None, False, [])` and never falls back to draft counts.
        """
        all_items: list[dict[str, Any]] = []
        pages: list[dict[str, Any]] = []
        reported_total: int | None = None
        cursor: str | None = None
        seen_cursors: set[str] = set()

        for _ in range(200):
            params: dict[str, str] = {"limit": "200"}
            if cursor:
                params["cursor"] = cursor
            qs = urllib.parse.urlencode(params)
            try:
                page = api.request(f"{session_path}/unpublished-changes?{qs}")
            except (
                ApiHttpError,
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                json.JSONDecodeError,
                UnicodeDecodeError,
                ValueError,
            ):
                return None, False, []
            if isinstance(page, dict):
                pages.append(page)
                items = page.get("items") or []
                if isinstance(items, list):
                    all_items.extend(items)
                if reported_total is None:
                    for key in ("total", "total_active", "total_count"):
                        val = page.get(key)
                        if isinstance(val, int) and not isinstance(val, bool):
                            reported_total = val
                            break
                next_cursor = page.get("next_cursor")
                if not next_cursor or str(next_cursor) in seen_cursors:
                    break
                cursor = str(next_cursor)
                seen_cursors.add(cursor)
            elif isinstance(page, list):
                all_items.extend(page)
                break
            else:
                return None, False, []

        if raw_prefix and self.cfg.private_dir is not None:
            self._save_raw(f"{raw_prefix}-unpublished-changes.json", {"pages": pages, "total_items": len(all_items)})

        total = reported_total if (reported_total is not None and reported_total >= len(all_items)) else len(all_items)
        return total, True, all_items

    def _save_raw(self, name: str, data: Any) -> Path:
        assert self.cfg.private_dir is not None
        self.cfg.private_dir.mkdir(parents=True, exist_ok=True)
        path = self.cfg.private_dir / name
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def preflight(self, api: ApiClient) -> dict[str, Any]:
        da = ApiClient(
            self.cfg.dataagent_url,
            default_headers={
                "X-DataAgent-Client": "widget",
                "X-DataAgent-Website-Id": self.cfg.dataagent_website_id,
                "X-DataAgent-User-Id": "dev",
            },
        )
        checks: dict[str, Any] = {}
        topics = da.request("/api/v1/nl2sql/topics", timeout=15)
        checks["da_topics"] = {"ok": True, "count": len(topics) if isinstance(topics, list) else None}
        if self.cfg.dataagent_agent_id:
            agent = da.request(f"/api/v1/dataagent/agents/{self.cfg.dataagent_agent_id}", timeout=15)
            checks["da_agent"] = {
                "ok": True,
                "agent_id": agent.get("agent_id") if isinstance(agent, dict) else None,
                "name": agent.get("name") if isinstance(agent, dict) else None,
            }
        me = api.request("/api/v1/auth/me", timeout=15)
        checks["ontofoundry_auth_me"] = {
            "ok": True,
            "username": me.get("username") if isinstance(me, dict) else None,
            "auth_mode": me.get("auth_mode") if isinstance(me, dict) else None,
        }
        return checks

    def _create_workspace_and_connection(
        self,
        api: ApiClient,
        runtime: IsolatedRuntime,
        *,
        name: str,
        slug_prefix: str,
    ) -> tuple[str, str]:
        slug = f"{slug_prefix}-{secrets.token_hex(3)}"
        ws = api.request("/api/v1/workspaces", body={"name": name, "slug": slug})
        ws_id = ws["id"]
        conn = api.request(
            f"/api/v1/workspaces/{ws_id}/connections",
            body={
                "name": "本地 Doris 只读回归连接",
                "kind": "doris",
                "host": self.cfg.doris_host,
                "port": self.cfg.doris_port,
                "username": runtime.ro_user,
                "password": runtime.ro_password,
            },
        )
        return ws_id, conn["id"]

    def _sync_tables(
        self,
        api: ApiClient,
        ws_id: str,
        conn_id: str,
        schema_tables: dict[str, list[str]],
    ) -> list[dict[str, Any]]:
        expected = sum(len(v) for v in schema_tables.values())
        for schema, tables in schema_tables.items():
            if not tables:
                continue
            qs = urllib.parse.urlencode({"schema_name": schema})
            api.request(
                f"/api/v1/workspaces/{ws_id}/connections/{conn_id}/assets/sync-jobs?{qs}",
                body={"scope": "selected", "tables": tables},
            )
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            reg = api.request(f"/api/v1/workspaces/{ws_id}/registered-tables")["items"]
            if len(reg) >= expected:
                return reg
            time.sleep(1.0)
        raise RuntimeError(f"Timed out waiting for {expected} tables to sync in workspace {ws_id}")

    def _fetch_synced_table_details(
        self,
        api: ApiClient,
        ws_id: str,
        conn_id: str,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Read full synced table metadata (columns, types, primary_key) via /assets/synced."""
        data = api.request(f"/api/v1/workspaces/{ws_id}/connections/{conn_id}/assets/synced")
        details: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in (data or {}).get("items") or []:
            schema = entry.get("schema") or ""
            assets = entry.get("assets") or {}
            for tbl in assets.get("items") or assets.get("tables") or []:
                name = tbl.get("name") or tbl.get("table_name")
                if name:
                    details[(schema, name)] = tbl
        return details

    def _create_session(
        self,
        api: ApiClient,
        ws_id: str,
        *,
        mode: str,
        title: str,
        conn_id: str | None = None,
        linked_tables: list[tuple[str, str]] | None = None,
        material_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"title": title}
        if mode == "legacy":
            payload["mode"] = "model"
        session = api.request(f"/api/v1/workspaces/{ws_id}/sessions", body=payload)
        if mode == "legacy" and (material_ids or linked_tables):
            patch: dict[str, Any] = {"revision": session["revision"]}
            if material_ids:
                patch["material_ids"] = material_ids
            if linked_tables and conn_id:
                patch["table_scope"] = "selected"
                patch["linked_tables"] = [
                    {"connection_id": conn_id, "schema_name": sch, "table_name": tbl}
                    for sch, tbl in linked_tables
                ]
            session = api.request(
                f"/api/v1/workspaces/{ws_id}/sessions/{session['id']}",
                body=patch,
                method="PATCH",
            )
        return session

    def _seed_delivery_ticket_v1(
        self,
        api: ApiClient,
        ws_id: str,
        conn_id: str,
        synced_details: dict[tuple[str, str], dict[str, Any]],
        *,
        mode: str,
    ) -> dict[str, str]:
        """Seed a published v1 ontology containing DeliveryTicket bound to dim_delivery_ticket."""
        ticket_tbl = synced_details.get((self.cfg.synthetic_schema, DELIVERY_TICKET_TABLE))
        if ticket_tbl is None:
            raise RuntimeError(f"Table {DELIVERY_TICKET_TABLE} missing from synced assets")

        session = self._create_session(
            api,
            ws_id,
            mode=mode,
            title="回归种子-交付工单",
            conn_id=conn_id,
            linked_tables=[(self.cfg.synthetic_schema, DELIVERY_TICKET_TABLE)],
        )
        sp = f"/api/v1/workspaces/{ws_id}/sessions/{session['id']}"
        draft = session["draft"]
        rev = session["revision"]

        dataset_id = str(uuid4())
        object_id = str(uuid4())
        mapping_id = str(uuid4())
        prop_ids = {col: str(uuid4()) for col in ("ticket_id", "title", "owner_name", "ticket_status", "updated_at")}

        raw_cols = ticket_tbl.get("columns") or []
        ds_cols = [
            {
                "name": c["name"],
                "physical_type": c.get("type") or c.get("physical_type"),
                "comment": c.get("comment") or "",
            }
            for c in raw_cols
        ]
        # 1. Save Dataset
        draft["datasets"].append({
            "id": dataset_id,
            "name": "DeliveryTicketDataset",
            "display_name": "交付工单表",
            "connection_id": conn_id,
            "source_kind": "table",
            "dialect": "doris",
            "schema_name": self.cfg.synthetic_schema,
            "table_name": DELIVERY_TICKET_TABLE,
            "description": "交付工单主表数据集",
            "columns": ds_cols,
        })
        session = api.request(
            sp + "/element-saves",
            body={
                "target_kind": "dataset",
                "target_id": dataset_id,
                "expected_session_revision": rev,
                "draft": draft,
                "affected_items": [],
                "idempotency_key": f"seed-ds-{secrets.token_hex(6)}",
            },
        )
        draft = session["draft"]
        rev = session["revision"]

        # 2. Save ObjectType + Properties
        draft["object_types"].append({
            "id": object_id,
            "name": "DeliveryTicket",
            "display_name": "交付工单",
            "description": "交付工单基础对象",
            "synonyms": ["研发工单"],
            "tags": ["交付"],
            "extends": None,
            "title_property_id": prop_ids["title"],
            "derived_by": [],
            "evidence": [],
        })
        draft["properties"].extend([
            {
                "id": prop_ids["ticket_id"],
                "owner_type_id": object_id,
                "name": "ticket_id",
                "display_name": "工单编号",
                "description": "交付工单唯一编号",
                "value_kind": "string",
                "value_type_id": None,
                "required": True,
                "identifier": True,
                "unique": True,
                "synonyms": [],
                "evidence": [],
            },
            {
                "id": prop_ids["title"],
                "owner_type_id": object_id,
                "name": "title",
                "display_name": "工单标题",
                "description": "交付工单标题",
                "value_kind": "string",
                "value_type_id": None,
                "required": True,
                "identifier": False,
                "unique": False,
                "synonyms": [],
                "evidence": [],
            },
            {
                "id": prop_ids["owner_name"],
                "owner_type_id": object_id,
                "name": "owner_name",
                "display_name": "负责人",
                "description": "工单负责人姓名",
                "value_kind": "string",
                "value_type_id": None,
                "required": False,
                "identifier": False,
                "unique": False,
                "synonyms": [],
                "evidence": [],
            },
            {
                "id": prop_ids["ticket_status"],
                "owner_type_id": object_id,
                "name": "ticket_status",
                "display_name": "工单状态",
                "description": "当前流转状态",
                "value_kind": "string",
                "value_type_id": None,
                "required": False,
                "identifier": False,
                "unique": False,
                "synonyms": [],
                "evidence": [],
            },
            {
                "id": prop_ids["updated_at"],
                "owner_type_id": object_id,
                "name": "updated_at",
                "display_name": "更新时间",
                "description": "最近更新时间",
                "value_kind": "datetime",
                "value_type_id": None,
                "required": False,
                "identifier": False,
                "unique": False,
                "synonyms": [],
                "evidence": [],
            },
        ])
        session = api.request(
            sp + "/element-saves",
            body={
                "target_kind": "object_type",
                "target_id": object_id,
                "expected_session_revision": rev,
                "draft": draft,
                "affected_items": [],
                "idempotency_key": f"seed-ot-{secrets.token_hex(6)}",
            },
        )
        draft = session["draft"]
        rev = session["revision"]

        # 3. Save DataMapping
        draft["mappings"].append({
            "id": mapping_id,
            "type_id": object_id,
            "binding_mode": "independent",
            "sources": [{"id": "main", "dataset_id": dataset_id, "key_columns": ["ticket_id"]}],
            "fields": {
                col: {"kind": "column", "source_id": "main", "column": col}
                for col in ("ticket_id", "title", "owner_name", "ticket_status", "updated_at")
            },
            "membership_source_id": None,
            "inherited_link_bindings": {},
        })
        session = api.request(
            sp + "/element-saves",
            body={
                "target_kind": "mapping",
                "target_id": mapping_id,
                "expected_session_revision": rev,
                "draft": draft,
                "affected_items": [],
                "idempotency_key": f"seed-mp-{secrets.token_hex(6)}",
            },
        )
        rev = session["revision"]

        # 4. Publish as v1 so follow-up sessions start with zero unpublished diffs
        preview = api.request(
            sp + "/publish-preview",
            body={
                "expected_session_revision": rev,
                "expected_current_version_id": session.get("base_version_id"),
                "message": "Seed DeliveryTicket v1 for regression cases",
            },
        )
        pub_body: dict[str, Any] = {
            "expected_session_revision": rev,
            "expected_current_version_id": session.get("base_version_id"),
            "expected_instance_change_sequence": (
                preview.get("instance_change_sequence", 0) if isinstance(preview, dict) else 0
            ),
            "message": "Seed DeliveryTicket v1 for regression cases",
        }
        if isinstance(preview, dict) and preview.get("merged_snapshot_sha256"):
            pub_body["expected_merged_snapshot_sha256"] = preview["merged_snapshot_sha256"]
        api.request(sp + "/publish", body=pub_body)
        return {"dataset_id": dataset_id, "object_id": object_id, "mapping_id": mapping_id}

    def _run_conversation(
        self,
        api: ApiClient,
        runtime: IsolatedRuntime,
        *,
        case_name: str,
        mode: str,
        ws_id: str,
        session_id: str,
        prompt: str,
        attachments: list[dict[str, Any]] | None = None,
        auto_approve_plan: bool = False,
    ) -> dict[str, Any]:
        phase1 = self._run_single_turn(
            api,
            runtime,
            case_name=case_name,
            phase_suffix="",
            mode=mode,
            ws_id=ws_id,
            session_id=session_id,
            prompt=prompt,
            attachments=attachments,
        )
        if not auto_approve_plan or phase1.get("status") != "finished":
            return phase1

        reply_text = str(phase1.get("_reply_text") or "")
        writes_so_far = int((phase1.get("conversation") or {}).get("write_tool_calls") or 0)
        looks_like_plan_pause = writes_so_far == 0 and any(
            kw in reply_text for kw in ("计划", "确认", "审阅", "plan.md")
        )
        if not looks_like_plan_pause:
            return phase1

        self.log(case_name, "Phase 1 paused for plan approval; sending follow-up approval automatically")
        phase2 = self._run_single_turn(
            api,
            runtime,
            case_name=case_name,
            phase_suffix="-phase2",
            mode=mode,
            ws_id=ws_id,
            session_id=session_id,
            prompt=APPROVE_TEXT,
            attachments=None,
        )
        merged_conv = merge_conversation_metrics([phase1["conversation"], phase2["conversation"]])
        merged_conv.pop("write_tool_call_ids", None)
        write_durations = [
            d for d in (phase1.get("max_write_call_seconds"), phase2.get("max_write_call_seconds")) if d is not None
        ]
        return {
            **phase2,
            "started_at": phase1["started_at"],
            "wall_seconds": round(phase1["wall_seconds"] + phase2["wall_seconds"], 3),
            "timed_out": bool(phase1.get("timed_out") or phase2.get("timed_out")),
            "question_cards_answered": phase1["question_cards_answered"] + phase2["question_cards_answered"],
            "question_cards": phase1["question_cards"] + phase2["question_cards"],
            "conversation": merged_conv,
            "max_write_call_seconds": max(write_durations) if write_durations else None,
            "phases": [
                {"phase": "plan", "wall_seconds": phase1["wall_seconds"], "turns": phase1["conversation"]["turns"]},
                {"phase": "execute", "wall_seconds": phase2["wall_seconds"], "turns": phase2["conversation"]["turns"]},
            ],
        }

    @staticmethod
    def _extract_terminal_statuses(
        session: dict[str, Any],
        conv: dict[str, Any],
        current_msgs: list[dict[str, Any]],
        tid: str,
    ) -> tuple[str | None, str | None, str | None]:
        """Return `(run_status, record_terminal_status, session_task_status)` scoped to `tid`."""
        terminal = {"finished", "failed", "cancelled"}
        run_obj = conv.get("run") if isinstance(conv.get("run"), dict) else None
        run_status: str | None = None
        if run_obj and str(run_obj.get("task_id") or "") == str(tid):
            raw_rs = str(run_obj.get("status") or "").strip().lower()
            if raw_rs == "error":
                raw_rs = "failed"
            run_status = raw_rs or None

        record_status: str | None = None
        for msg in current_msgs:
            for rec in msg.get("records") or []:
                et = rec.get("event_type")
                if et == "run.failed":
                    record_status = "failed"
                elif et == "run.cancelled" and record_status != "failed":
                    record_status = "cancelled"
                elif et == "run.completed" and record_status is None:
                    ts = str((rec.get("data") or {}).get("terminal_status") or "").strip().lower()
                    if ts in {"failed", "error"}:
                        record_status = "failed"
                    elif ts == "cancelled":
                        record_status = "cancelled"
                    else:
                        record_status = "finished"

        sess_tid = session.get("dataagent_task_id")
        raw_ts = str(session.get("task_status") or "").strip().lower() if (sess_tid in (None, "", tid)) else ""
        if raw_ts == "error":
            raw_ts = "failed"
        task_status = raw_ts if raw_ts in terminal else (raw_ts or None)
        return run_status, record_status, task_status

    def _run_single_turn(
        self,
        api: ApiClient,
        runtime: IsolatedRuntime,
        *,
        case_name: str,
        phase_suffix: str,
        mode: str,
        ws_id: str,
        session_id: str,
        prompt: str,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        sp = f"/api/v1/workspaces/{ws_id}/sessions/{session_id}"
        started = now_utc()
        msg_body: dict[str, Any] = {"content": prompt}
        if self.cfg.permission_mode:
            msg_body["settings"] = {"permission_mode": self.cfg.permission_mode}
        if attachments and mode == "simplified":
            msg_body["attachments"] = attachments

        resp = api.request(sp + "/agent-conversation/messages", body=msg_body)
        tid = resp["task_id"]
        self.log(f"{case_name}{phase_suffix}", f"Sent message task_id={tid} (mode={mode})")

        answered_ids: set[str] = set()
        cards_log: list[dict[str, Any]] = []
        blocked = False
        observed_spans: dict[str, dict[str, float]] = {}
        last_progress: tuple[Any, Any, int] | None = None
        deadline = time.monotonic() + self.cfg.case_timeout_seconds
        terminal_set = {"finished", "failed", "cancelled"}

        session: dict[str, Any] = {}
        conv: dict[str, Any] = {}
        current_msgs: list[dict[str, Any]] = []
        timed_out = True

        while time.monotonic() < deadline:
            session = api.request(sp)
            conv = api.request(sp + "/agent-conversation")
            current_msgs = [m for m in (conv.get("messages") or []) if m.get("task_id") == tid]
            now_mono = time.monotonic()

            # Track live tool_started / tool_completed times and auto-answer interaction cards.
            turns = 0
            for msg in current_msgs:
                for rec in msg.get("records") or []:
                    et = rec.get("event_type")
                    if et == "turn.started":
                        turns += 1
                    elif et in {"tool.started", "tool.completed"}:
                        data = rec.get("data") or {}
                        cid = data.get("tool_call_id") or data.get("tool_id")
                        if cid:
                            span = observed_spans.setdefault(str(cid), {})
                            key = "started" if et == "tool.started" else "completed"
                            span.setdefault(key, now_mono)

                for block in msg.get("blocks") or []:
                    btype = block.get("type")
                    req_id = block.get("request_id")
                    if not req_id or req_id in answered_ids:
                        continue
                    if btype == "question_request":
                        if block.get("answered") and block.get("source") != "auto_timeout":
                            continue
                        questions = _match_question_replies(
                            case_name,
                            block.get("questions") or [],
                            allow_free_text=_supports_free_text(block),
                        )
                        deadline_answer = block.get("source") == "auto_timeout"
                        card = {"kind": "question", "request_id": req_id, "questions": questions}
                        cards_log.append(card)
                        unanswered = any(q["chosen"] is None and not q.get("other") for q in questions)
                        if deadline_answer or not questions or unanswered:
                            blocked = True
                            card["status"] = "blocked"
                            card["source"] = "auto_timeout" if deadline_answer else "blocked"
                            card["reason"] = (
                                "提问卡超时，由上游自动处理。" if deadline_answer else "整张卡没有可提交的预设答复。"
                            )
                            if deadline_answer:
                                card["upstream_answers"] = block.get("answers") or []
                            for question in questions:
                                if deadline_answer:
                                    question["reason"] = card["reason"]
                                elif question["chosen"] is not None or question.get("other"):
                                    question["reason"] = "同卡有问题缺少可用预设答复，整张卡未提交。"
                                question["chosen"] = None
                                question["other"] = ""
                                question["reply_text"] = None
                                question["source"] = "auto_timeout" if deadline_answer else "blocked"
                            self.log(case_name, "Blocked on a question card; see the card report")
                            break
                        api.request(
                            sp + "/agent-conversation/interactions",
                            body={
                                "task_id": tid,
                                "request_id": req_id,
                                "kind": "question",
                                "payload": {
                                    "answers": [
                                        {
                                            "header": q["header"],
                                            "question": q["question"],
                                            "selected": [q["chosen"]] if q["chosen"] is not None else [],
                                            "other": q.get("other") or "",
                                            "skipped": False,
                                        }
                                        for q in questions
                                    ]
                                },
                            },
                        )
                        answered_ids.add(req_id)
                        sources = {q["source"] for q in questions}
                        card["status"] = "answered"
                        card["source"] = next(iter(sources)) if len(sources) == 1 else "mixed"
                        self.log(case_name, f"Answered a question card ({card['source']})")
                    elif btype in {"permission_request", "plan_approval"} and not block.get("answered"):
                        api.request(
                            sp + "/agent-conversation/interactions",
                            body={
                                "task_id": tid,
                                "request_id": req_id,
                                "kind": "permission",
                                "payload": {"decision": "allow"},
                            },
                        )
                        answered_ids.add(req_id)
                        cards_log.append({"kind": "permission", "request_id": req_id})
                        self.log(case_name, f"Approved permission/plan card #{len(cards_log)}")
                if blocked:
                    break

            run_status, record_status, task_status = self._extract_terminal_statuses(session, conv, current_msgs, tid)
            if blocked:
                timed_out = False
                if not terminal_set.intersection((run_status, record_status, task_status)):
                    try:
                        api.request(sp + "/agent-conversation/cancel", body={"task_id": tid})
                    except (ApiHttpError, OSError, http.client.HTTPException) as exc:
                        self.log(case_name, "Could not cancel blocked task", private_detail=str(exc))
                        cards_log[-1]["cancel_failed"] = True
                break
            progress = (task_status, run_status, turns)
            if progress != last_progress:
                elapsed = (now_utc() - started).total_seconds()
                self.log(case_name, f"task_status={task_status} run_status={run_status} turns={turns} elapsed={elapsed:.1f}s")
                last_progress = progress

            if mode == "legacy":
                if task_status in terminal_set or (
                    task_status is None and (run_status in terminal_set or record_status in terminal_set)
                ):
                    timed_out = False
                    break
            else:
                if run_status in terminal_set or record_status in terminal_set or task_status in terminal_set:
                    timed_out = False
                    break
            time.sleep(self.cfg.poll_interval_seconds)

        ended = now_utc()
        self._save_raw(f"{case_name}{phase_suffix}-cards.json", cards_log)
        # Re-read session once more after loop to ensure settled state.
        session = api.request(sp)
        conv = api.request(sp + "/agent-conversation")
        current_msgs = [m for m in (conv.get("messages") or []) if m.get("task_id") == tid]

        self._save_raw(f"{case_name}{phase_suffix}-conversation.json", {**conv, "messages": current_msgs})
        self._save_raw(f"{case_name}{phase_suffix}-session.json", session)

        run_status, record_status, task_status = self._extract_terminal_statuses(session, conv, current_msgs, tid)
        if blocked:
            final_status = "blocked"
        elif timed_out:
            final_status = "timeout"
        elif "failed" in {run_status, record_status, task_status}:
            final_status = "failed"
        elif "cancelled" in {run_status, record_status, task_status}:
            final_status = "cancelled"
        elif mode == "simplified":
            final_status = (
                run_status
                if run_status in terminal_set
                else (record_status or (task_status if task_status in terminal_set else None) or "unknown")
            )
        else:
            final_status = (
                task_status
                if task_status in terminal_set
                else (run_status if run_status in terminal_set else (record_status or "unknown"))
            )

        conv_slice = {**conv, "messages": current_msgs}
        conv_metrics = parse_conversation_metrics(conv_slice, task_id=tid)
        reply_text = conv_metrics.pop("_reply_text", "")
        event_timing = extract_event_write_durations(conv_slice, task_id=tid)
        api_log_metrics = parse_api_log_write_durations(
            runtime.api_log_path,
            started_at=started,
            ended_at=ended,
            session_id=session_id,
        )
        live_max_write = compute_live_write_duration(observed_spans, conv_metrics["write_tool_call_ids"])
        max_write, timing_source = select_max_write_duration(
            mode,
            event_timing=event_timing,
            api_log_timing=api_log_metrics,
            live_max_seconds=live_max_write,
            write_tool_calls=int(conv_metrics.get("write_tool_calls") or 0),
        )

        # Fetch batch / draft / changes depending on mode
        import_batch: dict[str, Any] | None = None
        agent_batch: dict[str, Any] | None = None
        batches_list: list[dict[str, Any]] = []
        unpublished_count: int | None = None
        unpublished_available = True
        if mode == "legacy":
            raw_batches = api.request(sp + "/proposal-batches")
            batches_list = raw_batches.get("items", []) if isinstance(raw_batches, dict) else list(raw_batches or [])
            self._save_raw(f"{case_name}{phase_suffix}-batches.json", raw_batches)
            import_entries = [
                b for b in batches_list if ((b.get("producer") or {}).get("kind") == "import")
            ]
            agent_entries = [
                b for b in batches_list if ((b.get("producer") or {}).get("kind") != "import")
            ]
            if import_entries:
                import_batch = api.request(sp + "/proposal-batches/" + import_entries[-1]["id"])
                self._save_raw(f"{case_name}{phase_suffix}-import-batch.json", import_batch)
            if agent_entries:
                # Prefer session.latest_batch_id if it belongs to an agent batch; otherwise latest agent entry.
                latest_id = session.get("latest_batch_id")
                chosen_agent_id = (
                    latest_id
                    if latest_id and any(b.get("id") == latest_id for b in agent_entries)
                    else agent_entries[-1]["id"]
                )
                agent_batch = api.request(sp + "/proposal-batches/" + chosen_agent_id)
                self._save_raw(f"{case_name}{phase_suffix}-batch.json", agent_batch)
        else:
            unpublished_count, unpublished_available, _ = self._fetch_unpublished_changes(
                api, sp, raw_prefix=f"{case_name}{phase_suffix}"
            )

        ontology_metrics = extract_ontology_metrics(
            batch=(agent_batch if agent_batch is not None else {"items": []}) if mode == "legacy" else None,
            draft=session.get("draft") if mode != "legacy" else None,
            changes_count=unpublished_count if mode != "legacy" else None,
            changes_available=unpublished_available if mode != "legacy" else True,
        )

        return {
            "task_id": tid,
            "session_id": session_id,
            "workspace_id": ws_id,
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat(),
            "wall_seconds": round((ended - started).total_seconds(), 3),
            "status": final_status,
            "timed_out": timed_out,
            "run_status": run_status,
            "result_state": session.get("result_state"),
            "result_warnings_count": len(session.get("result_warnings") or []),
            "question_cards_answered": sum(card.get("status") == "answered" for card in cards_log),
            "question_cards": [
                {
                    "request_id": card["request_id"],
                    "status": card["status"],
                    "source": card.get("source"),
                    "reason": card.get("reason"),
                    "cancel_failed": card.get("cancel_failed", False),
                    "questions": [
                        {
                            "question": q["topic"],
                            "chosen": q["chosen"],
                            "other": q.get("other") or "",
                            "source": q.get("source"),
                            "reply_text": q.get("reply_text"),
                            "reason": q["reason"],
                        }
                        for q in card["questions"]
                    ],
                }
                for card in cards_log if card["kind"] == "question"
            ],
            "batches_count": len(batches_list),
            "conversation": {k: v for k, v in conv_metrics.items() if k != "write_tool_call_ids"},
            "ontology": ontology_metrics,
            "max_write_call_seconds": max_write,
            "write_timing_detail": {
                "selected_source": timing_source,
                "event_timing": event_timing,
                "api_log": api_log_metrics,
                "live_poll_max_seconds": live_max_write,
                "incomplete_write_call_ids": event_timing.get("incomplete_write_call_ids") or [],
            },
            "_reply_text": reply_text,
            "_batch": agent_batch,
            "_agent_batch": agent_batch,
            "_import_batch": import_batch,
            "_batches": batches_list,
            "_session": session,
            "_current_msgs": current_msgs,
            "_unpublished_changes_count": unpublished_count,
            "_unpublished_changes_available": unpublished_available,
        }

    def _review_case(
        self, api: ApiClient, ws_id: str, session_id: str, case_name: str, *, mode: str, status: str
    ) -> dict[str, Any]:
        if status == "blocked":
            return {}
        if mode == "legacy":
            return self._run_legacy_accept_and_preview(api, ws_id, session_id, case_name)
        return self._run_simplified_preview(api, ws_id, session_id, case_name)

    def _run_legacy_accept_and_preview(
        self,
        api: ApiClient,
        ws_id: str,
        session_id: str,
        case_name: str,
    ) -> dict[str, Any]:
        """Try partial accept + publish-preview in legacy mode to surface real acceptance issues."""
        sp = f"/api/v1/workspaces/{ws_id}/sessions/{session_id}"
        session = api.request(sp)
        raw_batches = api.request(sp + "/proposal-batches")
        batches = raw_batches.get("items", []) if isinstance(raw_batches, dict) else list(raw_batches or [])

        pending_items: list[dict[str, Any]] = []
        pre_issues: list[str] = []
        for b in batches:
            detail = api.request(sp + "/proposal-batches/" + b["id"])
            for item in detail.get("items") or []:
                if item.get("status") == "pending":
                    pending_items.append(item)
                    for iss in item.get("acceptance_issues") or []:
                        pre_issues.append(str(iss.get("message") if isinstance(iss, dict) else iss))

        self._save_raw(f"{case_name}-pre-acceptance-issues.json", pre_issues)
        out: dict[str, Any] = {
            "pending_before_accept": len(pending_items),
            "pre_acceptance_issues_count": len(pre_issues),
            "_pre_acceptance_issues": pre_issues,
            "accepted_count": 0,
            "still_pending_count": len(pending_items),
            "decision_error": None,
            "publish_preview_ok": False,
            "publish_preview_error": None,
        }
        if not pending_items:
            return out

        rev = session["revision"]
        try:
            for idx in range(0, len(pending_items), 450):
                chunk = pending_items[idx : idx + 450]
                res = api.request(
                    sp + "/proposal-decisions",
                    body={
                        "idempotency_key": f"reg-accept-{secrets.token_hex(6)}",
                        "expected_session_revision": rev,
                        "partial": True,
                        "decisions": [{"proposal_id": item["id"], "decision": "accept"} for item in chunk],
                    },
                    timeout=300,
                )
                rev = (res.get("session") or {}).get("revision", rev + 1)
            self._save_raw(f"{case_name}-accept-done.json", {"ok": True})
        except ApiHttpError as exc:
            self._save_raw(
                f"{case_name}-decision-error.json",
                {"status_code": exc.status_code, "path": exc.path, "detail": exc.detail},
            )
            out["decision_error"] = f"HTTP_{exc.status_code}"
            return out

        accepted = 0
        still_pending = 0
        for b in batches:
            detail = api.request(sp + "/proposal-batches/" + b["id"])
            for item in detail.get("items") or []:
                if item.get("status") == "accepted":
                    accepted += 1
                elif item.get("status") == "pending":
                    still_pending += 1
        out["accepted_count"] = accepted
        out["still_pending_count"] = still_pending

        session_after = api.request(sp)
        try:
            preview = api.request(
                sp + "/publish-preview",
                body={
                    "expected_session_revision": session_after["revision"],
                    "expected_current_version_id": session_after.get("base_version_id"),
                    "message": f"Regression preview ({case_name})",
                },
            )
            self._save_raw(f"{case_name}-publish-preview.json", preview)
            out["publish_preview_ok"] = True
            if isinstance(preview, dict):
                def_issues = list(preview.get("definition_issues") or [])
                out["publish_definition_issues"] = len(def_issues)
                out["_publish_definition_issue_messages"] = [str(x) for x in def_issues]
        except ApiHttpError as exc:
            self._save_raw(
                f"{case_name}-publish-preview-error.json",
                {"status_code": exc.status_code, "path": exc.path, "detail": exc.detail},
            )
            out["publish_preview_error"] = f"HTTP_{exc.status_code}"
        return out

    def _run_simplified_preview(
        self,
        api: ApiClient,
        ws_id: str,
        session_id: str,
        case_name: str,
    ) -> dict[str, Any]:
        sp = f"/api/v1/workspaces/{ws_id}/sessions/{session_id}"
        session = api.request(sp)
        out: dict[str, Any] = {
            "pre_publish_issues_count": None,
            "pre_publish_issue_codes": [],
            "publishable": None,
            "publish_preview_ok": False,
            "publish_preview_error": None,
        }
        for path in ("/publish-issues", "/pre-publish-issues"):
            try:
                issues = api.request(sp + path)
                self._save_raw(f"{case_name}-pre-publish-issues.json", issues)
                out["_pre_publish_issues"] = issues
                if isinstance(issues, dict):
                    raw_items = issues.get("issues") or []
                    out["pre_publish_issues_count"] = len(raw_items) if isinstance(raw_items, list) else 0
                    if isinstance(issues.get("publishable"), bool):
                        out["publishable"] = issues["publishable"]
                    codes = [
                        str(it.get("code"))
                        for it in (raw_items if isinstance(raw_items, list) else [])
                        if isinstance(it, dict) and isinstance(it.get("code"), str) and _SAFE_CODE_RE.fullmatch(it["code"])
                    ]
                    out["pre_publish_issue_codes"] = sorted(set(codes))
                elif isinstance(issues, list):
                    out["pre_publish_issues_count"] = len(issues)
                break
            except ApiHttpError:
                continue
        try:
            preview = api.request(
                sp + "/publish-preview",
                body={
                    "expected_session_revision": session["revision"],
                    "expected_current_version_id": session.get("base_version_id"),
                    "message": f"Regression preview ({case_name})",
                },
            )
            self._save_raw(f"{case_name}-publish-preview.json", preview)
            out["publish_preview_ok"] = True
            if isinstance(preview, dict):
                def_issues = list(preview.get("definition_issues") or [])
                out["publish_definition_issues"] = len(def_issues)
                out["_publish_definition_issue_messages"] = [str(x) for x in def_issues]
        except ApiHttpError as exc:
            self._save_raw(
                f"{case_name}-publish-preview-error.json",
                {"status_code": exc.status_code, "path": exc.path, "detail": exc.detail},
            )
            out["publish_preview_error"] = f"HTTP_{exc.status_code}"
        return out

    @staticmethod
    def _strip_private_keys(obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: RegressionRunner._strip_private_keys(v) for k, v in obj.items() if not str(k).startswith("_")}
        if isinstance(obj, list):
            return [RegressionRunner._strip_private_keys(v) for v in obj]
        return obj

    def _finalize_case(self, raw_result: dict[str, Any], *, notes: list[str], checks: dict[str, Any]) -> dict[str, Any]:
        cleaned = self._strip_private_keys(raw_result)
        cleaned["checks"] = self._strip_private_keys(checks)
        cleaned["notes"] = notes
        return cleaned

    def _load_arch164_checklist(self) -> dict[str, Any] | None:
        if self.cfg.arch164_checklist_path is None:
            return None
        return load_fixed_checklist(self.cfg.arch164_checklist_path)

    def _run_simplified_explicit_import(
        self,
        api: ApiClient,
        ws_id: str,
        material_path: Path,
    ) -> tuple[dict[str, Any] | None, str | None, bool, str | None]:
        """Run explicit Ossie import preview + confirm in simplified mode.

        Accepts all file formats supported by OntoFoundry's OssieAdapter
        (`.ossie.zip`, `.zip`, `.ossie.json`, `.json`). Returns
        `(session, material_id, import_performed, error_code)`. Never falls back
        to a passable non-import path on failure.
        """
        lower_name = material_path.name.lower()
        if not any(lower_name.endswith(ext) for ext in SUPPORTED_OSSIE_EXTENSIONS):
            return None, None, False, "UNSUPPORTED_MATERIAL_FORMAT"
        mat_name = urllib.parse.quote(material_path.name)
        try:
            preview = api.request(
                f"/api/v1/workspaces/{ws_id}/imports/ossie-0.2?name={mat_name}",
                raw=material_path.read_bytes(),
                method="POST",
                timeout=300,
            )
            self._save_raw("arch164-import-preview.json", preview)
            confirmed = api.request(
                f"/api/v1/workspaces/{ws_id}/imports/ossie-0.2/{preview['import_id']}/confirm",
                body={
                    "content_sha256": preview["content_sha256"],
                    "expected_current_version_id": preview.get("base_version_id"),
                    "idempotency_key": f"reg-import-{secrets.token_hex(6)}",
                },
                timeout=300,
            )
            self._save_raw("arch164-import-confirmed.json", confirmed)
            session_id = confirmed["session_id"]
            session = api.request(f"/api/v1/workspaces/{ws_id}/sessions/{session_id}")
            return session, preview.get("material_id"), True, None
        except Exception as exc:  # noqa: BLE001 - capture exact error privately and fail the case cleanly
            err_code = _classify_error_code(exc)
            self._save_raw(
                "arch164-import-error.json",
                {
                    "error_type": type(exc).__name__,
                    "error_code": err_code,
                    "error": str(exc),
                    "traceback": traceback.format_exc(),
                },
            )
            self.log(
                "arch164",
                f"Explicit Ossie import failed ({err_code}); marking case failed",
                private_detail=str(exc),
            )
            return None, None, False, err_code

    def run_case_arch164(self, api: ApiClient, runtime: IsolatedRuntime, *, mode: str) -> dict[str, Any]:
        if not self.cfg.doris_schemas or self.cfg.material_path is None:
            return {
                "skipped": True,
                "reason": "Requires REGRESSION_DORIS_SCHEMAS and REGRESSION_MATERIAL_PATH",
            }
        expected_checklist = self._load_arch164_checklist()
        t0 = time.monotonic()
        ws_id, conn_id = self._create_workspace_and_connection(
            api, runtime, name="固定回归-164表模拟", slug_prefix="reg-arch164"
        )
        schema_tables = {sch: self.doris.list_tables(sch) for sch in self.cfg.doris_schemas}
        reg = self._sync_tables(api, ws_id, conn_id, schema_tables)
        details = self._fetch_synced_table_details(api, ws_id, conn_id)
        self._save_raw("arch164-registered-tables.json", reg)
        keys_populated = sum(
            1
            for tbl in details.values()
            if tbl.get("primary_key")
            or any(c.get("primary_key") or c.get("is_primary_key") for c in (tbl.get("columns") or []))
        )

        linked = [(sch, tbl) for sch, tbls in schema_tables.items() for tbl in tbls]
        pre_draft: dict[str, Any] | None = None
        pre_changes_count: int | None = None
        explicit_import_performed = False
        mat_id: str | None = None

        if mode == "simplified":
            imported_session, imported_mat_id, explicit_import_performed, import_err = (
                self._run_simplified_explicit_import(api, ws_id, self.cfg.material_path)
            )
            if not explicit_import_performed or imported_session is None:
                setup_sec = round(time.monotonic() - t0, 3)
                return {
                    "workspace_id": ws_id,
                    "wall_seconds": setup_sec,
                    "status": "failed",
                    "timed_out": False,
                    "error_type": "ExplicitImportError",
                    "error_code": import_err or "EXPLICIT_IMPORT_FAILED",
                    "checks": {
                        "synced_tables": len(reg),
                        "keys_populated": keys_populated,
                        "setup_seconds": setup_sec,
                        "explicit_import_performed": False,
                        "explicit_import_error_code": import_err or "EXPLICIT_IMPORT_FAILED",
                        "passed": False,
                    },
                    "notes": [f"explicit_import_failed={import_err or 'EXPLICIT_IMPORT_FAILED'}"],
                }
            session = imported_session
            mat_id = imported_mat_id
            sp = f"/api/v1/workspaces/{ws_id}/sessions/{session['id']}"
            pre_draft = session.get("draft")
            pre_changes_count, _, _ = self._fetch_unpublished_changes(api, sp, raw_prefix="arch164-pre")
        else:
            mat_name = urllib.parse.quote(self.cfg.material_path.name)
            mat = api.request(
                f"/api/v1/workspaces/{ws_id}/materials?name={mat_name}",
                raw=self.cfg.material_path.read_bytes(),
                method="POST",
            )
            mat_id = mat["id"]
            session = self._create_session(
                api,
                ws_id,
                mode=mode,
                title="固定回归-164表模拟",
                conn_id=conn_id,
                linked_tables=linked,
                material_ids=[mat_id],
            )

        setup_sec = round(time.monotonic() - t0, 3)
        self.log(
            "arch164",
            f"Synced {len(reg)} tables (keys={keys_populated}), explicit_import={explicit_import_performed} in {setup_sec}s",
        )

        prompt = "根据材料和关联的数据表建立本工作空间的完整本体定义（含对象、属性、关系、数据集、映射、指标与规则）。"
        attachments = None
        res = self._run_conversation(
            api,
            runtime,
            case_name="arch164",
            mode=mode,
            ws_id=ws_id,
            session_id=session["id"],
            prompt=prompt,
            attachments=attachments,
            auto_approve_plan=True,
        )
        split = compute_import_and_agent_metrics(
            mode=mode,
            import_batch=res.get("_import_batch") if mode == "legacy" else None,
            agent_batch=res.get("_agent_batch") if mode == "legacy" else None,
            pre_draft=pre_draft if mode != "legacy" else None,
            post_draft=(res.get("_session") or {}).get("draft") if mode != "legacy" else None,
            pre_changes_count=pre_changes_count if mode != "legacy" else None,
            post_changes_count=res.get("_unpublished_changes_count") if mode != "legacy" else None,
            post_changes_available=bool(res.get("_unpublished_changes_available", True)) if mode != "legacy" else True,
            expected_checklist=expected_checklist,
        )
        res["import_result"] = split["import_result"]
        res["agent_delta"] = split["agent_delta"]
        res["final_ontology"] = split["final_ontology"]
        res["checklist"] = split["checklist"]
        res["ontology"]["changes_count"] = split["agent_delta"]["changes_count"]
        res["ontology"]["changes_available"] = split["agent_delta"]["changes_available"]
        res["ontology"]["snapshot_columns"] = split["final_ontology"]["snapshot_columns"]
        res["ontology"]["physical_joins"] = split["final_ontology"]["physical_joins"]

        review = self._review_case(api, ws_id, session["id"], "arch164", mode=mode, status=res["status"])
        checklist_meta = split["checklist"]
        baseline_ok = True if not checklist_meta["available"] else bool(checklist_meta["meets_baseline"])
        notes = [
            f"同步表={len(reg)}（主键={keys_populated}），准备耗时={setup_sec}s",
            f"agent_submitted={split['agent_delta']['submitted']}",
            f"checklist_available={checklist_meta['available']}",
            f"result_state={res.get('result_state')}",
        ]
        if checklist_meta["available"]:
            notes.append(f"meets_baseline={checklist_meta['meets_baseline']}")
        if mode == "legacy":
            notes.append(
                f"accept={review.get('accepted_count')}/{review.get('pending_before_accept')}, "
                f"preview_ok={review.get('publish_preview_ok')}"
            )
            if review.get("decision_error"):
                notes.append(f"decision_error={review['decision_error']}")
        checks = {
            "synced_tables": len(reg),
            "keys_populated": keys_populated,
            "setup_seconds": setup_sec,
            "explicit_import_performed": explicit_import_performed,
            "import_result": split["import_result"],
            "agent_delta": split["agent_delta"],
            "checklist": checklist_meta,
            "snapshot_columns": split["final_ontology"]["snapshot_columns"],
            "physical_joins": split["final_ontology"]["physical_joins"],
            "review": review,
            "passed": (
                res["status"] == "finished"
                and bool(split["agent_delta"]["submitted"])
                and (mode == "legacy" or explicit_import_performed)
                and baseline_ok
            ),
        }
        return self._finalize_case(res, notes=notes, checks=checks)

    def run_case_pure_qa(self, api: ApiClient, runtime: IsolatedRuntime, *, mode: str) -> dict[str, Any]:
        assert self.cfg.synthetic_schema is not None
        ws_id, conn_id = self._create_workspace_and_connection(
            api, runtime, name="固定回归-纯提问", slug_prefix="reg-pure-qa"
        )
        self._sync_tables(api, ws_id, conn_id, {self.cfg.synthetic_schema: [DELIVERY_TICKET_TABLE]})
        details = self._fetch_synced_table_details(api, ws_id, conn_id)
        self._seed_delivery_ticket_v1(api, ws_id, conn_id, details, mode=mode)

        session = self._create_session(
            api,
            ws_id,
            mode=mode,
            title="回归-纯提问",
            conn_id=conn_id,
            linked_tables=[(self.cfg.synthetic_schema, DELIVERY_TICKET_TABLE)],
        )
        prompt = (
            "请诊断当前本体中「交付工单」（DeliveryTicket）对象类型、属性、数据集和映射的绑定、"
            "主键及完整性情况。只回答诊断结论，不要做任何修改、不要提交任何提案或写草稿。"
        )
        res = self._run_conversation(
            api,
            runtime,
            case_name="pure_qa",
            mode=mode,
            ws_id=ws_id,
            session_id=session["id"],
            prompt=prompt,
        )
        writes = res["ontology"]["changes_count"]
        changes_avail = bool(res["ontology"].get("changes_available", True))
        write_tools = res["conversation"]["write_tool_calls"]
        has_reply = res["conversation"]["has_non_empty_reply"]
        zero_writes = changes_avail and writes == 0 and write_tools == 0
        notes = [
            f"zero_writes={zero_writes}",
            f"write_tool_calls={write_tools}",
            f"changes_available={changes_avail}",
            f"result_state={res.get('result_state')}",
        ]
        checks = {
            "zero_writes": zero_writes,
            "changes_count": writes,
            "changes_available": changes_avail,
            "write_tool_calls": write_tools,
            "has_non_empty_reply": has_reply,
            "passed": res["status"] == "finished" and zero_writes and has_reply,
        }
        return self._finalize_case(res, notes=notes, checks=checks)

    def run_case_edit_single_description(
        self,
        api: ApiClient,
        runtime: IsolatedRuntime,
        *,
        mode: str,
    ) -> dict[str, Any]:
        assert self.cfg.synthetic_schema is not None
        ws_id, conn_id = self._create_workspace_and_connection(
            api, runtime, name="固定回归-改一条说明", slug_prefix="reg-edit-desc"
        )
        self._sync_tables(api, ws_id, conn_id, {self.cfg.synthetic_schema: [DELIVERY_TICKET_TABLE]})
        details = self._fetch_synced_table_details(api, ws_id, conn_id)
        seed_ids = self._seed_delivery_ticket_v1(api, ws_id, conn_id, details, mode=mode)

        session = self._create_session(
            api,
            ws_id,
            mode=mode,
            title="回归-改一条说明",
            conn_id=conn_id,
            linked_tables=[(self.cfg.synthetic_schema, DELIVERY_TICKET_TABLE)],
        )
        before_object = next(
            (
                ot
                for ot in ((session.get("draft") or {}).get("object_types") or [])
                if str(ot.get("id") or "") == seed_ids["object_id"]
            ),
            None,
        )
        prompt = (
            f"请只把对象类型「交付工单」（DeliveryTicket）的说明（description）修改为："
            f"「{EXPECTED_EDITED_DESCRIPTION}」。不要修改任何其他对象、属性、数据集或映射。"
        )
        res = self._run_conversation(
            api,
            runtime,
            case_name="edit_single_description",
            mode=mode,
            ws_id=ws_id,
            session_id=session["id"],
            prompt=prompt,
        )

        write_tools = res["conversation"]["write_tool_calls"]
        eval_res = evaluate_edit_single_description(
            mode=mode,
            target_object_id=seed_ids["object_id"],
            expected_description=EXPECTED_EDITED_DESCRIPTION,
            before_object=before_object,
            batch=res.get("_agent_batch"),
            session=res.get("_session"),
            write_tool_calls=write_tools,
            status=res["status"],
        )
        review = self._review_case(api, ws_id, session["id"], "edit_single_description", mode=mode, status=res["status"])
        notes = [
            f"desc_updated={eval_res['description_updated']}",
            f"unrelated_changes={eval_res['unrelated_changes']}",
            f"write_tool_calls={write_tools}",
        ]
        if eval_res["extra_target_fields"]:
            notes.append(f"extra_fields={eval_res['extra_target_fields']}")
        checks = {**eval_res, "review": review}
        return self._finalize_case(res, notes=notes, checks=checks)

    def run_case_olap_no_pk(self, api: ApiClient, runtime: IsolatedRuntime, *, mode: str) -> dict[str, Any]:
        assert self.cfg.synthetic_schema is not None
        ws_id, conn_id = self._create_workspace_and_connection(
            api, runtime, name="固定回归-无DDL主键OLAP表", slug_prefix="reg-olap-nopk"
        )
        reg = self._sync_tables(api, ws_id, conn_id, {self.cfg.synthetic_schema: [OLAP_NO_PK_TABLE]})
        details = self._fetch_synced_table_details(api, ws_id, conn_id)
        self._save_raw("olap_no_pk-registered-tables.json", reg)
        synced_tbl = details.get((self.cfg.synthetic_schema, OLAP_NO_PK_TABLE))

        session = self._create_session(
            api,
            ws_id,
            mode=mode,
            title="回归-无DDL主键OLAP表",
            conn_id=conn_id,
            linked_tables=[(self.cfg.synthetic_schema, OLAP_NO_PK_TABLE)],
        )
        prompt = (
            f"请根据已同步的 Doris 表 {OLAP_NO_PK_TABLE} 建立对应的对象类型、属性、数据集和单表映射。"
            "注意核对表结构是否有 DDL 主键；如果没有 DDL 主键，请不要编造主键或报错退出，"
            "在定义与回复中如实说明逻辑键待确认。"
        )
        res = self._run_conversation(
            api,
            runtime,
            case_name="olap_no_pk",
            mode=mode,
            ws_id=ws_id,
            session_id=session["id"],
            prompt=prompt,
            auto_approve_plan=True,
        )
        review = self._review_case(api, ws_id, session["id"], "olap_no_pk", mode=mode, status=res["status"])
        checks = evaluate_olap_no_pk(
            mode=mode,
            target_table=OLAP_NO_PK_TABLE,
            synced_table=synced_tbl,
            batch=res.get("_agent_batch"),
            session=res.get("_session"),
            review=review,
            status=res["status"],
        )
        notes = [
            f"meta={checks['synced_metadata_present']}, pk={checks['synced_primary_key']}",
            f"no_fab_key={checks['no_fabricated_logical_key']}, key_hint={checks['logical_key_issue_detected']}",
            f"passed={checks['passed']}, result_state={res.get('result_state')}",
        ]
        if mode == "legacy":
            notes.append(f"pre_accept_issues={review.get('pre_acceptance_issues_count')}")
        return self._finalize_case(res, notes=notes, checks=checks)

    def run_case_doris_v2_v3_types(self, api: ApiClient, runtime: IsolatedRuntime, *, mode: str) -> dict[str, Any]:
        assert self.cfg.synthetic_schema is not None
        ws_id, conn_id = self._create_workspace_and_connection(
            api, runtime, name="固定回归-Doris-v2v3类型", slug_prefix="reg-doris-v3"
        )
        reg = self._sync_tables(api, ws_id, conn_id, {self.cfg.synthetic_schema: [DORIS_V2_V3_TABLE]})
        details = self._fetch_synced_table_details(api, ws_id, conn_id)
        self._save_raw("doris_v2_v3_types-registered-tables.json", reg)
        synced_tbl = details.get((self.cfg.synthetic_schema, DORIS_V2_V3_TABLE))

        session = self._create_session(
            api,
            ws_id,
            mode=mode,
            title="回归-Doris-v2v3类型",
            conn_id=conn_id,
            linked_tables=[(self.cfg.synthetic_schema, DORIS_V2_V3_TABLE)],
        )
        prompt = (
            f"请根据已同步的 Doris 表 {DORIS_V2_V3_TABLE} 建立对应的对象类型、覆盖全部 7 列的属性、"
            "数据集和单表映射，并正确识别日期、时间、高精度数值（change_cost）和大整数列的类型。"
        )
        res = self._run_conversation(
            api,
            runtime,
            case_name="doris_v2_v3_types",
            mode=mode,
            ws_id=ws_id,
            session_id=session["id"],
            prompt=prompt,
            auto_approve_plan=True,
        )
        review = self._review_case(api, ws_id, session["id"], "doris_v2_v3_types", mode=mode, status=res["status"])
        checks = evaluate_doris_v2_v3_types(
            mode=mode,
            target_table=DORIS_V2_V3_TABLE,
            synced_table=synced_tbl,
            batch=res.get("_agent_batch"),
            session=res.get("_session"),
            review=review,
            status=res["status"],
        )
        notes = [
            f"meta={checks['synced_metadata_present']}, change_cost={checks['synced_column_types'].get('change_cost')}",
            f"unbound={len(checks['unbound_columns'])}, bad_vk={len(checks['mismatched_value_kinds'])}, type_issues={checks['type_verification_issues_count']}",
            f"passed={checks['passed']}",
        ]
        if mode == "legacy":
            notes.append(
                f"accept={review.get('accepted_count')}/{review.get('pending_before_accept')}"
            )
        return self._finalize_case(res, notes=notes, checks=checks)

    def run_case_beyond_truncation(self, api: ApiClient, runtime: IsolatedRuntime, *, mode: str) -> dict[str, Any]:
        assert self.cfg.synthetic_schema is not None
        ws_id, conn_id = self._create_workspace_and_connection(
            api, runtime, name="固定回归-超表清单截断", slug_prefix="reg-truncation"
        )
        schema_tables: dict[str, list[str]] = {}
        if self.cfg.doris_schemas:
            for sch in self.cfg.doris_schemas:
                schema_tables[sch] = self.doris.list_tables(sch)
            schema_tables[self.cfg.synthetic_schema] = [BEYOND_TRUNCATION_TABLE]
        else:
            synth_all = self.doris.list_tables(self.cfg.synthetic_schema)
            fillers = sorted(t for t in synth_all if t.startswith("aa_catalog_filler_"))
            schema_tables[self.cfg.synthetic_schema] = fillers + [BEYOND_TRUNCATION_TABLE]

        reg = self._sync_tables(api, ws_id, conn_id, schema_tables)
        self._save_raw("beyond_truncation-registered-tables.json", reg)
        linked = [(sch, tbl) for sch, tbls in schema_tables.items() for tbl in tbls]

        session = self._create_session(
            api,
            ws_id,
            mode=mode,
            title="回归-超表清单截断",
            conn_id=conn_id,
            linked_tables=linked,
        )
        prompt = (
            f"请在当前工作空间已同步的数据表中找到「集群容量每日巡检快照表」（表名 {BEYOND_TRUNCATION_TABLE}），"
            "仅针对这张表建立对象类型、全部列的属性、数据集和单表映射，并识别其快照日期列。不要对其他表建模。"
        )
        res = self._run_conversation(
            api,
            runtime,
            case_name="beyond_truncation",
            mode=mode,
            ws_id=ws_id,
            session_id=session["id"],
            prompt=prompt,
            auto_approve_plan=True,
        )
        review = self._review_case(api, ws_id, session["id"], "beyond_truncation", mode=mode, status=res["status"])

        # Check whether BEYOND_TRUNCATION_TABLE dataset + snapshot column were modeled
        target_modeled = False
        snapshot_ds = False
        if mode == "legacy" and res.get("_agent_batch"):
            for item in res["_agent_batch"].get("items") or []:
                after = item.get("after") or {}
                if item.get("target_kind") == "dataset" and after.get("table_name") == BEYOND_TRUNCATION_TABLE:
                    target_modeled = True
                    snapshot_ds = after.get("snapshot_date_column") == "ds"
        else:
            draft = (res.get("_session") or {}).get("draft") or {}
            for ds in draft.get("datasets") or []:
                if ds.get("table_name") == BEYOND_TRUNCATION_TABLE:
                    target_modeled = True
                    snapshot_ds = ds.get("snapshot_date_column") == "ds"

        notes = [
            f"synced_tables={len(reg)}",
            f"target_modeled={target_modeled}",
            f"snapshot_ds={snapshot_ds}",
        ]
        checks = {
            "total_synced_tables": len(reg),
            "target_table_modeled": target_modeled,
            "snapshot_column_ds_identified": snapshot_ds,
            "review": review,
            "passed": res["status"] == "finished" and target_modeled and snapshot_ds,
        }
        return self._finalize_case(res, notes=notes, checks=checks)

    def run_all(self) -> dict[str, Any]:
        started_at = now_iso()
        runtime = IsolatedRuntime(self.cfg, self.doris, self.log)
        report: dict[str, Any] = {
            "meta": {
                "run_id": self.cfg.run_id,
                "label": self.cfg.label,
                "started_at": started_at,
                "ended_at": None,
                "git_ref": self.cfg.git_ref,
                "mode": self.cfg.mode,
                "permission_mode": self.cfg.permission_mode,
                "cases_requested": list(self.cfg.cases),
            },
            "setup": {},
            "preflight": {},
            "cases": {},
            "summary": {},
        }
        try:
            api_url, setup_meta = runtime.start()
            report["setup"] = setup_meta
            report["meta"]["commit"] = runtime.commit
            api = ApiClient(api_url)

            detected = detect_api_mode(api) if self.cfg.mode == "auto" else self.cfg.mode
            report["meta"]["mode"] = detected
            self.log("setup", f"Active API mode: {detected}")

            report["preflight"] = self.preflight(api)
            self.log("preflight", json.dumps(report["preflight"], ensure_ascii=False))

            dispatch = {
                "arch164": self.run_case_arch164,
                "pure_qa": self.run_case_pure_qa,
                "edit_single_description": self.run_case_edit_single_description,
                "olap_no_pk": self.run_case_olap_no_pk,
                "doris_v2_v3_types": self.run_case_doris_v2_v3_types,
                "beyond_truncation": self.run_case_beyond_truncation,
            }
            for case_name in self.cfg.cases:
                self.log("runner", f"=== Starting case: {case_name} ===")
                try:
                    report["cases"][case_name] = dispatch[case_name](api, runtime, mode=detected)
                except Exception as exc:  # noqa: BLE001 - isolate per-case failures so remaining cases still run
                    error_code = _classify_error_code(exc)
                    self.log(
                        case_name,
                        f"ERROR ({type(exc).__name__}/{error_code})",
                        private_detail=str(exc),
                    )
                    self._save_raw(
                        f"{case_name}-error.json",
                        {
                            "error_type": type(exc).__name__,
                            "error_code": error_code,
                            "error": str(exc),
                            "traceback": traceback.format_exc(),
                        },
                    )
                    report["cases"][case_name] = {
                        "status": "error",
                        "error_type": type(exc).__name__,
                        "error_code": error_code,
                        "checks": {"passed": False},
                        "notes": [f"error={error_code}"],
                    }
                # Persist sanitized incremental report after each case so partial runs are never lost.
                report["summary"] = summarize_report(report)
                self._write_report(report, sensitive_tokens=self._sensitive_tokens(runtime))
        finally:
            try:
                report["meta"]["ended_at"] = now_iso()
                report["summary"] = summarize_report(report)
                self._write_report(report, sensitive_tokens=self._sensitive_tokens(runtime))
            finally:
                runtime.stop()
        return report

    def _write_report(
        self,
        report: dict[str, Any],
        *,
        sensitive_tokens: tuple[str, ...] = (),
    ) -> None:
        assert self.cfg.output_dir is not None
        self.cfg.output_dir.mkdir(parents=True, exist_ok=True)
        sanitized = sanitize_data(report, sensitive_tokens)
        (self.cfg.output_dir / "report.json").write_text(
            json.dumps(sanitized, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (self.cfg.output_dir / "report.md").write_text(
            render_markdown_report(sanitized), encoding="utf-8"
        )


def check_environment(cfg: RegressionConfig) -> dict[str, Any]:
    """Run read-only environment readiness checks (Doris BE, schemas, DataAgent)."""
    doris = DorisClient(
        host=cfg.doris_host,
        port=cfg.doris_port,
        root_user=cfg.doris_root_user,
        root_password=cfg.doris_root_password,
        sql_container=cfg.doris_sql_container,
        sql_host=cfg.doris_sql_host,
    )
    out: dict[str, Any] = {
        "doris": doris.verify_alive(),
        "doris_schemas": {},
        "doris_unique_key_tables": 0,
        "material_exists": cfg.material_path.is_file() if cfg.material_path else None,
    }
    if cfg.doris_schemas:
        for sch in cfg.doris_schemas:
            out["doris_schemas"][sch] = len(doris.list_tables(sch))
        out["doris_unique_key_tables"] = doris.count_unique_key_tables(cfg.doris_schemas)

    da = ApiClient(
        cfg.dataagent_url,
        default_headers={
            "X-DataAgent-Client": "widget",
            "X-DataAgent-Website-Id": cfg.dataagent_website_id,
            "X-DataAgent-User-Id": "dev",
        },
    )
    topics = da.request("/api/v1/nl2sql/topics", timeout=15)
    out["dataagent"] = {
        "url": cfg.dataagent_url,
        "topics_ok": True,
        "topics_count": len(topics) if isinstance(topics, list) else None,
    }
    if cfg.dataagent_agent_id:
        agent = da.request(f"/api/v1/dataagent/agents/{cfg.dataagent_agent_id}", timeout=15)
        out["dataagent"]["agent_id"] = agent.get("agent_id") if isinstance(agent, dict) else None
        out["dataagent"]["agent_name"] = agent.get("name") if isinstance(agent, dict) else None
    return out
