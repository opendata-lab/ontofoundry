"""Minimal isolated read-only MCP server exposing `odw_query_readonly` against one Doris schema.

Used by Step 7 (QA agent) when an external OpenDataWorks server is not running locally.
All queries execute using the per-run read-only Doris user scoped solely to the fictional schema,
and are validated as single read-only SELECT/WITH statements via sqlglot before execution.
"""

from __future__ import annotations

import datetime
import decimal
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pymysql
import sqlglot
from sqlglot import exp

PROTOCOL_VERSION = "2025-11-25"
MAX_ROWS = 1000
MAX_RESULT_BYTES = 120_000

TOOL_DEFINITION: dict[str, Any] = {
    "name": "odw_query_readonly",
    "title": "只读业务数据查询",
    "description": (
        "在已授权的 Doris 数据库上执行只读 SELECT 查询并返回结果行。"
        "仅允许单条 SELECT / WITH 查询，禁止写操作与多语句。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "sql": {
                "type": "string",
                "description": "要执行的只读 SELECT SQL 语句",
            },
            "database": {
                "type": "string",
                "description": "目标数据库名（默认使用已授权的虚构零售库）",
            },
            "description": {
                "type": "string",
                "description": "查询用途说明（可选）",
            },
        },
        "required": ["sql"],
        "additionalProperties": True,
    },
    "annotations": {
        "readOnlyHint": True,
        "destructiveHint": False,
    },
}


def _json_safe(value: Any) -> Any:
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def validate_readonly_sql(sql: str) -> str:
    """Ensure SQL parses as a single read-only SELECT/WITH/UNION statement."""
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        raise ValueError("SQL 不能为空")
    statements = sqlglot.parse(cleaned, read="mysql")
    if len(statements) != 1 or statements[0] is None:
        raise ValueError("只允许单条 SELECT 查询语句")
    stmt = statements[0]
    allowed_roots = (exp.Select, exp.Union, exp.Subquery)
    if not isinstance(stmt, allowed_roots):
        raise ValueError(f"只允许只读查询语句，拒绝：{type(stmt).__name__}")  # noqa: TRY004
    forbidden = (
        exp.Insert,
        exp.Update,
        exp.Delete,
        exp.Drop,
        exp.Alter,
        exp.Create,
        exp.TruncateTable,
        exp.Command,
        exp.Grant,
        exp.Revoke,
    )
    for node in stmt.walk():
        if isinstance(node, forbidden):
            raise ValueError(f"检测到禁止的写或管理子句：{type(node).__name__}")  # noqa: TRY004
    return cleaned


class DorisReadonlyMcpServer:
    """Background HTTP MCP server providing `odw_query_readonly` for one fictional schema."""

    def __init__(
        self,
        *,
        listen_host: str = "0.0.0.0",
        listen_port: int = 18061,
        doris_host: str = "127.0.0.1",
        doris_port: int = 9030,
        doris_user: str,
        doris_password: str,
        allowed_schema: str,
        auth_token: str | None = None,
    ) -> None:
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.doris_host = doris_host
        self.doris_port = doris_port
        self.doris_user = doris_user
        self.doris_password = doris_password
        self.allowed_schema = allowed_schema
        self.auth_token = auth_token
        self.query_log: list[dict[str, Any]] = []
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def execute_query(self, sql: str, database: str | None = None) -> dict[str, Any]:
        cleaned_sql = validate_readonly_sql(sql)
        target_db = (database or self.allowed_schema).strip()
        if target_db != self.allowed_schema:
            raise PermissionError(
                f"当前只读连接仅授权访问数据库 {self.allowed_schema}，拒绝访问 {target_db}"
            )
        started = time.monotonic()
        conn = pymysql.connect(
            host=self.doris_host,
            port=self.doris_port,
            user=self.doris_user,
            password=self.doris_password,
            database=target_db,
            charset="utf8mb4",
            connect_timeout=10,
            read_timeout=30,
            cursorclass=pymysql.cursors.DictCursor,
        )
        try:
            with conn.cursor() as cursor:
                cursor.execute(cleaned_sql)
                fetched = cursor.fetchmany(MAX_ROWS + 1)
        finally:
            conn.close()
        duration_ms = int((time.monotonic() - started) * 1000)
        has_more = len(fetched) > MAX_ROWS
        rows = [
            {str(k): _json_safe(v) for k, v in row.items()}
            for row in fetched[:MAX_ROWS]
        ]
        result = {
            "kind": "query_result",
            "database": target_db,
            "engine": "doris",
            "sql": cleaned_sql,
            "limit": MAX_ROWS,
            "notice": None,
            "rows": rows,
            "row_count": len(rows),
            "has_more": has_more,
            "duration_ms": duration_ms,
            "truncated_by_size": False,
        }
        self.query_log.append(
            {
                "database": target_db,
                "sql": cleaned_sql,
                "row_count": len(rows),
                "duration_ms": duration_ms,
            }
        )
        return result

    def handle_rpc_payload(self, body: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
        method = body.get("method")
        req_id = body.get("id")
        params = body.get("params") or {}

        if method == "notifications/initialized":
            return 202, None

        if method == "initialize":
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "fullflow-doris-readonly",
                        "version": "0.1.0",
                    },
                    "instructions": (
                        f"只读 Doris 查询工具，仅授权查询数据库 `{self.allowed_schema}`。"
                    ),
                },
            }

        if method == "ping":
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": [TOOL_DEFINITION]},
            }

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}
            if tool_name != "odw_query_readonly":
                return 200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {tool_name}"},
                }
            try:
                sql = str(arguments.get("sql") or "")
                db = arguments.get("database")
                data = self.execute_query(sql, str(db) if db else None)
                text = json.dumps(data, ensure_ascii=False)
                if len(text.encode("utf-8")) > MAX_RESULT_BYTES:
                    data["rows"] = data["rows"][:50]
                    data["row_count"] = len(data["rows"])
                    data["truncated_by_size"] = True
                    text = json.dumps(data, ensure_ascii=False)
                return 200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "structuredContent": data,
                        "isError": False,
                    },
                }
            except (ValueError, PermissionError, pymysql.MySQLError, sqlglot.errors.SqlglotError, OSError) as exc:
                err_payload = {"error": str(exc), "kind": "query_error"}
                return 200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}
                        ],
                        "structuredContent": err_payload,
                        "isError": True,
                    },
                }

        return 200, {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def start(self) -> None:
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    payload = json.dumps({"status": "ok"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(405)
                self.end_headers()

            def do_POST(self) -> None:
                if server_ref.auth_token:
                    auth = self.headers.get("Authorization", "")
                    if auth != f"Bearer {server_ref.auth_token}":
                        self.send_response(401)
                        self.end_headers()
                        return
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self.send_response(400)
                    self.end_headers()
                    return
                status, response = server_ref.handle_rpc_payload(body)
                if response is None:
                    self.send_response(status)
                    self.end_headers()
                    return
                payload = json.dumps(response, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._httpd = ThreadingHTTPServer((self.listen_host, self.listen_port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
