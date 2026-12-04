"""Run bounded, read-only Doris checks on the physical columns in a saved draft."""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from pathlib import Path

from .doris_fixtures import validate_identifier
from .join_columns import DraftJoinColumns, JoinLeg, table_key
from .metrics import _elements_from_draft


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 6) if denominator else None


class DraftSampler:
    def __init__(self, cursor, schemas: set[str], row_limit: int, deadline: float) -> None:
        self.cursor = cursor
        self.schemas = schemas
        self.row_limit = row_limit
        self.deadline = deadline

    def _table(self, table: str) -> str:
        schema, dot, name = table.partition(".")
        if not dot or schema not in self.schemas:
            raise ValueError("dataset_outside_allowed_schemas")
        return f"`{validate_identifier(schema)}`.`{validate_identifier(name)}`"

    def _projection(self, table: str, columns: tuple[str, ...]) -> str:
        select = ", ".join(f"`{validate_identifier(column)}` AS c{i}" for i, column in enumerate(columns))
        return f"SELECT {select} FROM {self._table(table)} LIMIT {self.row_limit}"

    def _query(self, sql: str) -> tuple:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        timeout = min(3, max(1, math.ceil(remaining)))
        self.cursor.execute(sql.replace("/* timeout */", f"/*+ SET_VAR(query_timeout = {timeout}) */"))
        return self.cursor.fetchone()

    def snapshot(self, table: str, column: str) -> dict:
        projection = self._projection(table, (column,))
        rows, populated, distinct = self._query(f"""
            SELECT /* timeout */ COUNT(*), COUNT(c0), COUNT(DISTINCT c0)
            FROM ({projection}) AS sampled
        """)
        return {
            "sample_rows": rows, "nonnull": populated, "distinct_values": distinct,
            "nonnull_rate": _rate(populated, rows),
        }

    def join(self, leg: JoinLeg) -> dict:
        left, right, pairs = leg
        left_columns, right_columns = zip(*pairs, strict=True)
        left_projection = self._projection(left, left_columns)
        right_projection = self._projection(right, right_columns)
        keys = ", ".join(f"c{i}" for i in range(len(pairs)))
        comparison = " AND ".join(f"l.c{i} = r.c{i}" for i in range(len(pairs)))
        nonnull = " AND ".join(f"c{i} IS NOT NULL" for i in range(len(pairs)))
        # Group before joining so duplicate keys cannot materialize a cross product.
        values = self._query(f"""
            WITH l AS (SELECT {keys}, COUNT(*) AS n FROM ({left_projection}) AS s GROUP BY {keys}),
                 r AS (SELECT {keys}, COUNT(*) AS n FROM ({right_projection}) AS s GROUP BY {keys}),
                 matches AS (
                     SELECT l.n AS source_n, SUM(COALESCE(r.n, 0)) AS target_n
                     FROM l LEFT JOIN r ON {comparison}
                     GROUP BY {", ".join(f"l.c{i}" for i in range(len(pairs)))}, l.n
                 )
            SELECT /* timeout */
                (SELECT COALESCE(SUM(n), 0) FROM l),
                (SELECT COALESCE(SUM(n), 0) FROM l WHERE {nonnull}),
                (SELECT COUNT(*) FROM l WHERE {nonnull}),
                (SELECT COALESCE(SUM(n), 0) FROM r),
                (SELECT COALESCE(SUM(n), 0) FROM r WHERE {nonnull}),
                (SELECT COUNT(*) FROM r WHERE {nonnull}),
                COALESCE(SUM(IF(target_n > 0, source_n, 0)), 0),
                COALESCE(SUM(source_n * target_n), 0),
                COALESCE(MAX(target_n), 0)
            FROM matches
        """)
        left_rows, left_key_rows, left_distinct, right_rows, right_key_rows, right_distinct, matched, pairs, max_fanout = (
            int(value) for value in values
        )
        return {
            "foreign_key_rows": left_rows,
            "endpoint_rows": right_rows,
            "foreign_key_null_rate": _rate(left_rows - left_key_rows, left_rows),
            "foreign_key_uniqueness": _rate(left_distinct, left_key_rows),
            "endpoint_key_uniqueness": _rate(right_distinct, right_key_rows),
            "matched_nonnull_foreign_key_rows": matched,
            "match_rate": _rate(matched, left_key_rows),
            "mean_fanout_when_matched": _rate(pairs, matched),
            "max_fanout_when_matched": max_fanout if matched else None,
        }


def sample_draft(draft: dict, sampler: DraftSampler) -> dict:
    elements = _elements_from_draft(draft)
    resolve_join = DraftJoinColumns(elements).resolve

    def measure(call, *args):
        try:
            return call(*args)
        except TimeoutError:
            return {"status": "deadline_exceeded"}
        except ValueError:
            return {"status": "unsupported_identifier_or_dataset"}
        except sampler.cursor.connection.Error as exc:
            # Doris errors can contain identifiers and query text.
            return {"status": "query_failed", "code": exc.args[0] if type(exc.args[0]) is int else None}

    snapshots, joins = [], []
    for ordinal, dataset in enumerate(draft.get("datasets") or [], 1):
        if column := dataset.get("snapshot_date_column"):
            snapshots.append({"draft_index": ordinal, **measure(sampler.snapshot, table_key(dataset), column)})
    join_samples = {}
    for ordinal, link in enumerate(draft.get("link_types") or [], 1):
        if link.get("data_join") is None:
            continue
        if signature := resolve_join(link):
            results = []
            for leg in signature:
                if leg not in join_samples:
                    join_samples[leg] = measure(sampler.join, leg)
                results.append(join_samples[leg])
            joins.append({"draft_index": ordinal, "comparisons": results})
        else:
            joins.append({"draft_index": ordinal, "status": "unresolved_join_columns"})
    return {"row_limit": sampler.row_limit, "snapshot_columns": snapshots, "physical_joins": joins}


def main() -> None:
    import pymysql

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("draft", type=Path, help="Saved draft or session JSON")
    parser.add_argument("--schemas", required=True, help="Comma-separated Doris schema allowlist")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9030)
    parser.add_argument("--user", required=True, help="Doris user with access to the allowed schemas")
    parser.add_argument("--rows", type=int, default=1000)
    parser.add_argument("--seconds", type=int, default=60)
    args = parser.parse_args()
    if not 1 <= args.rows <= 10_000 or not 1 <= args.seconds <= 120:
        parser.error("rows must be 1–10000 and seconds must be 1–120")
    schemas = {schema.strip() for schema in args.schemas.split(",") if schema.strip()}
    try:
        if not schemas:
            raise ValueError
        for schema in schemas:
            validate_identifier(schema)
    except ValueError:
        parser.error("invalid schema allowlist")
    saved = json.loads(args.draft.read_text(encoding="utf-8"))
    draft = saved.get("draft", saved)
    if not isinstance(draft, dict) or not isinstance(draft.get("datasets"), list):
        parser.error("expected a draft or session with a dataset collection")
    try:
        with pymysql.connect(
            host=args.host, port=args.port, user=args.user,
            password=os.environ.get("REGRESSION_DORIS_SAMPLE_PASSWORD", ""),
            connect_timeout=3, read_timeout=4, write_timeout=3,
        ) as conn, conn.cursor() as cursor:
            result = sample_draft(draft, DraftSampler(cursor, schemas, args.rows, time.monotonic() + args.seconds))
    except pymysql.Error:
        parser.exit(1, "Doris sampling connection failed.\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
