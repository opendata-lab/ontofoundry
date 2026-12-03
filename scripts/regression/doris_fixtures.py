"""Fictional Doris DDL fixtures and read-only user lifecycle for regression runs.

All schemas, tables, and comments generated here are 100% fictional and isolated
in a dedicated per-run synthetic database (unique `of_reg_synth_<hex>` by default).
Existing Doris databases (such as local simulation databases) are only granted
SELECT_PRIV and are never modified or dropped.
"""

from __future__ import annotations

import re
import subprocess
from contextlib import suppress
from dataclasses import dataclass

SCHEMA_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

DELIVERY_TICKET_TABLE = "dim_delivery_ticket"
OLAP_NO_PK_TABLE = "fact_service_event_dup"
DORIS_V2_V3_TABLE = "dim_release_metric_v3"
BEYOND_TRUNCATION_TABLE = "zz_capacity_audit_daily"


def validate_identifier(name: str) -> str:
    if not SCHEMA_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return name


def build_synthetic_table_ddl(schema: str, *, filler_count: int = 0) -> str:
    """Return Doris CREATE TABLE DDL statements for an already-created synthetic schema."""
    schema = validate_identifier(schema)
    statements: list[str] = [
        # 1. Clean UNIQUE KEY table for pure_qa and edit_single_description.
        f"""
CREATE TABLE `{schema}`.`{DELIVERY_TICKET_TABLE}` (
  `ticket_id` VARCHAR(64) NOT NULL COMMENT '工单编号',
  `title` VARCHAR(255) NOT NULL COMMENT '工单标题',
  `owner_name` VARCHAR(64) NULL COMMENT '负责人',
  `ticket_status` VARCHAR(32) NULL COMMENT '工单状态（open待处理/in_progress处理中/closed已关闭）',
  `updated_at` DATETIME NULL COMMENT '更新时间'
)
UNIQUE KEY(`ticket_id`)
COMMENT '交付工单主表'
DISTRIBUTED BY HASH(`ticket_id`) BUCKETS 1
PROPERTIES ("replication_num" = "1");
""".strip(),
        # 2. OLAP DUPLICATE KEY table with no DDL primary key (COLUMN_KEY='DUP').
        f"""
CREATE TABLE `{schema}`.`{OLAP_NO_PK_TABLE}` (
  `event_id` VARCHAR(64) NOT NULL COMMENT '事件编号',
  `service_code` VARCHAR(64) NOT NULL COMMENT '服务编码',
  `event_ts` DATETIME NOT NULL COMMENT '事件发生时间',
  `duration_ms` BIGINT NULL COMMENT '调用耗时毫秒',
  `status_code` VARCHAR(32) NULL COMMENT '状态码',
  `ds` DATE NOT NULL COMMENT '统计日期'
)
DUPLICATE KEY(`event_id`, `service_code`)
COMMENT '服务调用事件流水明细表（无DDL主键OLAP表）'
DISTRIBUTED BY HASH(`event_id`) BUCKETS 1
PROPERTIES ("replication_num" = "1");
""".strip(),
        # 3. Doris v2/v3 physical types table (DATEV2, DATETIMEV2, DECIMALV3, LARGEINT, STRING).
        f"""
CREATE TABLE `{schema}`.`{DORIS_V2_V3_TABLE}` (
  `release_id` VARCHAR(64) NOT NULL COMMENT '发布单号',
  `stat_date` DATEV2 NOT NULL COMMENT '统计日期',
  `created_at` DATETIMEV2(0) NOT NULL COMMENT '创建时间',
  `updated_at` DATETIMEV2(3) NULL COMMENT '更新时间',
  `change_cost` DECIMALV3(18, 4) NULL COMMENT '变更成本',
  `total_requests` LARGEINT NULL COMMENT '总请求数',
  `summary_note` STRING NULL COMMENT '发布说明'
)
UNIQUE KEY(`release_id`, `stat_date`)
COMMENT '发布度量日快照表（含Doris v2/v3类型）'
DISTRIBUTED BY HASH(`release_id`) BUCKETS 1
PROPERTIES ("replication_num" = "1");
""".strip(),
        # 4. Target table sorted alphabetically last so it falls beyond the legacy 6 KB table list cutoff.
        f"""
CREATE TABLE `{schema}`.`{BEYOND_TRUNCATION_TABLE}` (
  `audit_id` VARCHAR(64) NOT NULL COMMENT '容量巡检编号',
  `ds` DATE NOT NULL COMMENT '快照日期',
  `cluster_code` VARCHAR(64) NOT NULL COMMENT '集群编码',
  `cpu_peak_pct` DECIMAL(10, 2) NULL COMMENT 'CPU峰值利用率',
  `mem_peak_pct` DECIMAL(10, 2) NULL COMMENT '内存峰值利用率',
  `risk_level` VARCHAR(32) NULL COMMENT '风险等级（low低/medium中/high高）'
)
UNIQUE KEY(`audit_id`, `ds`)
COMMENT '集群容量每日巡检快照表'
DISTRIBUTED BY HASH(`audit_id`) BUCKETS 1
PROPERTIES ("replication_num" = "1");
""".strip(),
    ]

    for idx in range(1, filler_count + 1):
        name = f"aa_catalog_filler_{idx:03d}"
        statements.append(
            f"""
CREATE TABLE `{schema}`.`{name}` (
  `record_id` VARCHAR(64) NOT NULL COMMENT '目录占位记录编号',
  `ds` DATE NOT NULL COMMENT '统计日期',
  `metric_code` VARCHAR(64) NULL COMMENT '指标编码',
  `metric_val` BIGINT NULL COMMENT '指标数值'
)
UNIQUE KEY(`record_id`, `ds`)
COMMENT '合成目录占位表编号{idx:03d}用于验证大表清单截断场景'
DISTRIBUTED BY HASH(`record_id`) BUCKETS 1
PROPERTIES ("replication_num" = "1");
""".strip()
        )
    return "\n\n".join(statements) + "\n"


def build_synthetic_ddl(schema: str, *, filler_count: int = 0) -> str:
    """Return Doris DDL creating a brand-new synthetic database and its fictional tables.

    Never emits DROP DATABASE so an existing database cannot be destroyed.
    """
    schema = validate_identifier(schema)
    return f"CREATE DATABASE `{schema}`;\n\n" + build_synthetic_table_ddl(schema, filler_count=filler_count)


@dataclass
class DorisClient:
    """Thin MySQL-protocol client wrapper for local Doris administration."""

    host: str = "127.0.0.1"
    port: int = 9030
    root_user: str = "root"
    root_password: str = ""
    sql_container: str | None = "dataagent-mysql"
    sql_host: str = "host.docker.internal"

    def execute(self, sql: str, *, batch: bool = True) -> str:
        cmd: list[str]
        if self.sql_container:
            cmd = [
                "docker",
                "exec",
                "-i",
                self.sql_container,
                "mysql",
                "-h",
                self.sql_host,
                f"-P{self.port}",
                f"-u{self.root_user}",
            ]
        else:
            cmd = [
                "mysql",
                "-h",
                self.host,
                f"-P{self.port}",
                f"-u{self.root_user}",
            ]
        if self.root_password:
            cmd.append(f"-p{self.root_password}")
        if batch:
            cmd.append("-N")
        proc = subprocess.run(cmd, input=sql, text=True, capture_output=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Doris SQL failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc.stdout

    def verify_alive(self) -> dict[str, object]:
        out = self.execute("SHOW BACKENDS\\G", batch=False)
        alive = "Alive: true" in out
        tablet_match = re.search(r"TabletNum:\s*(\d+)", out)
        return {
            "backend_alive": alive,
            "tablet_num": int(tablet_match.group(1)) if tablet_match else None,
        }

    def list_databases(self) -> set[str]:
        out = self.execute("SHOW DATABASES;")
        return {line.strip() for line in out.splitlines() if line.strip()}

    def list_tables(self, schema: str) -> list[str]:
        schema = validate_identifier(schema)
        out = self.execute(f"SHOW TABLES FROM `{schema}`;")
        return [line.strip() for line in out.splitlines() if line.strip()]

    def count_unique_key_tables(self, schemas: tuple[str, ...]) -> int:
        if not schemas:
            return 0
        quoted = ", ".join(f"'{validate_identifier(s)}'" for s in schemas)
        out = self.execute(
            "SELECT COUNT(DISTINCT CONCAT(table_schema, '.', table_name)) "
            f"FROM information_schema.columns WHERE table_schema IN ({quoted}) AND column_key = 'UNI';"
        )
        return int(out.strip() or "0")

    def create_readonly_user(self, username: str, password: str, schemas: tuple[str, ...]) -> str:
        username = validate_identifier(username)
        if not re.fullmatch(r"[A-Za-z0-9_]+", password):
            raise ValueError("Password must be alphanumeric for safe SQL literal construction")
        grants = [
            f"DROP USER IF EXISTS '{username}'@'%';",
            f"CREATE USER '{username}'@'%' IDENTIFIED BY '{password}';",
        ]
        for schema in schemas:
            s = validate_identifier(schema)
            grants.append(f"GRANT SELECT_PRIV ON internal.`{s}`.* TO '{username}'@'%';")
        self.execute("\n".join(grants))
        return self.execute(f"SHOW GRANTS FOR '{username}'@'%';").strip()

    def drop_user(self, username: str) -> None:
        username = validate_identifier(username)
        self.execute(f"DROP USER IF EXISTS '{username}'@'%';")

    def setup_synthetic_schema(self, schema: str, *, filler_count: int = 0) -> list[str]:
        schema = validate_identifier(schema)
        if schema in self.list_databases():
            raise RuntimeError(
                f"Synthetic Doris database `{schema}` already exists; refusing to overwrite or drop it."
            )
        # CREATE DATABASE without IF NOT EXISTS also guards against concurrent creation races.
        self.execute(f"CREATE DATABASE `{schema}`;")
        try:
            self.execute(build_synthetic_table_ddl(schema, filler_count=filler_count))
            return self.list_tables(schema)
        except Exception:
            with suppress(Exception):
                self.drop_synthetic_schema(schema)
            raise

    def drop_synthetic_schema(self, schema: str) -> None:
        schema = validate_identifier(schema)
        self.execute(f"DROP DATABASE IF EXISTS `{schema}`;")
