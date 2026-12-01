"""Visible source schemas and table listings, constrained by the connection configuration."""

import re

from sqlalchemy import inspect, text

from ontofoundry_api.services.errors import ServiceError

_DORIS_AGG_EXTRA = frozenset({
    "SUM",
    "MAX",
    "MIN",
    "REPLACE",
    "REPLACE_IF_NOT_NULL",
    "HLL_UNION",
    "BITMAP_UNION",
    "QUANTILE_UNION",
    "GENERIC",
})
_DORIS_UNIQUE_OR_AGG_DDL = re.compile(r"\b(?:UNIQUE|AGGREGATE|PRIMARY)\s+KEY\s*\(", re.IGNORECASE)
_DORIS_DUP_DDL = re.compile(r"\bDUPLICATE\s+KEY\s*\(", re.IGNORECASE)

# MySQL and Doris list their own system databases next to business ones.
SYSTEM_SCHEMAS = {"information_schema", "mysql", "performance_schema", "sys", "__internal_schema"}
# Kept for readers of the Doris catalog path.
DORIS_SYSTEM_SCHEMAS = SYSTEM_SCHEMAS


def is_doris(source):
    return getattr(source, "info", {}).get("source_kind") == "doris"


def schema_allowed(connection, schema):
    """Whether the connection's configuration lets the platform read this schema."""
    if not schema:
        return connection.kind == "postgresql"
    config = connection.config_json
    # MySQL and Doris connections cover every permitted business database.
    if connection.kind in {"mysql", "doris"} and schema in SYSTEM_SCHEMAS:
        return False
    allowed = config.get("schemas")
    return not allowed or schema in allowed


def require_schema(connection, schema):
    if not schema and connection.kind != "postgresql":
        raise ServiceError("请选择库", code="SCHEMA_REQUIRED", status_code=422)
    if not schema_allowed(connection, schema):
        raise ServiceError("该库不在连接允许的范围内", code="SCHEMA_NOT_ALLOWED", status_code=403)


def visible_schemas(connection, source):
    names = inspect(source).get_schema_names()
    # Some servers (seen on Doris) list an empty name; it is not a selectable library.
    return sorted({name for name in names if name and name.strip() and schema_allowed(connection, name)})


def require_source_schema(source, schema):
    """Never let server-wide readers fall back to a driver's default database."""
    if not schema and getattr(source, "info", {}).get("source_kind") in {"mysql", "doris"}:
        raise ServiceError("请选择库", code="SCHEMA_REQUIRED", status_code=422)


def list_tables(source, schema):
    """Table and view names of one schema.

    Doris is read through information_schema with an explicit schema filter
    instead of the MySQL dialect's SHOW statements.
    """
    require_source_schema(source, schema)
    if is_doris(source):
        rows = source.execute(
            text("SELECT TABLE_NAME FROM information_schema.tables WHERE TABLE_SCHEMA = :schema"),
            {"schema": schema},
        )
        return sorted({row[0] for row in rows})
    inspector = inspect(source)
    return sorted(set(inspector.get_table_names(schema=schema) + inspector.get_view_names(schema=schema)))


def _doris_primary_key(columns):
    """Return Doris key column names in ordinal order.

    When MySQL-compatible key metadata is enabled, PRI marks the primary key
    and UNI/MUL mark secondary indexes. Released Doris instead reports the table
    model in COLUMN_KEY: UNI (Unique) and AGG (Aggregate) uniquely identify
    rows, whereas DUP (Duplicate) is only a sort prefix.
    """
    keys = [(c[0], (c[5] or "").strip().upper()) for c in columns]
    if any(key == "PRI" for _, key in keys):
        return [name for name, key in keys if key == "PRI"]
    return [name for name, key in keys if key in {"UNI", "AGG"}]


def _doris_fallback_primary_key(source, schema, name, columns, shown, *, is_view: bool):
    """Resolve primary keys from SHOW FULL COLUMNS when information_schema.COLUMN_KEY is blank.

    Official Doris SHOW FULL COLUMNS reports Key as YES/NO for all key models
    (including Duplicate Key sort prefixes), so YES columns are only treated as
    primary keys when SHOW CREATE TABLE confirms UNIQUE/AGGREGATE/PRIMARY KEY
    (or, if DDL cannot be read, non-key Extra carries Doris aggregate functions).
    """
    if is_view:
        return []
    by_field = {str(row.get("Field") or row.get("field")): row for row in shown}
    shown_keys = [
        (c[0], str((by_field.get(c[0]) or {}).get("Key") or (by_field.get(c[0]) or {}).get("key") or "").strip().upper())
        for c in columns
    ]
    if any(key in {"PRI", "UNI", "AGG"} for _, key in shown_keys):
        return _doris_primary_key(
            [(c[0], c[1], c[2], c[3], c[4], key) for c, (_, key) in zip(columns, shown_keys, strict=True)]
        )
    yes_cols = [col for col, key in shown_keys if key == "YES"]
    if not yes_cols:
        return []
    quote = lambda value: "`" + value.replace("`", "``") + "`"  # noqa: E731
    try:
        ddl_row = source.exec_driver_sql(f"SHOW CREATE TABLE {quote(schema)}.{quote(name)}").mappings().first()
        ddl = ""
        if ddl_row:
            ddl = str(
                ddl_row.get("Create Table")
                or ddl_row.get("create table")
                or (list(ddl_row.values())[1] if len(ddl_row) > 1 else "")
                or ""
            )
        if _DORIS_UNIQUE_OR_AGG_DDL.search(ddl):
            return yes_cols
        if _DORIS_DUP_DDL.search(ddl):
            return []
    except Exception:
        pass
    # If DDL is unavailable, only treat YES columns as keys when non-key columns
    # explicitly carry Doris Aggregate model functions in Extra (never guess on Duplicate).
    for col, key in shown_keys:
        if key == "YES":
            continue
        extra = str((by_field.get(col) or {}).get("Extra") or (by_field.get(col) or {}).get("extra") or "").strip().upper()
        if any(token in _DORIS_AGG_EXTRA for token in re.split(r"[\s,;()]+", extra) if token):
            return yes_cols
    return []


def read_doris_table(source, schema, name, observed_at):
    require_source_schema(source, schema)
    params = {"schema": schema, "name": name}
    table = source.execute(
        text("SELECT TABLE_TYPE, TABLE_COMMENT FROM information_schema.tables WHERE TABLE_SCHEMA = :schema AND TABLE_NAME = :name"),
        params,
    ).first()
    if table is None:
        return {"name": name, "schema": schema, "missing": True, "observed_at": observed_at}
    columns = source.execute(
        text(
            "SELECT COLUMN_NAME, COLUMN_TYPE, DATA_TYPE, IS_NULLABLE, COLUMN_COMMENT, COLUMN_KEY FROM information_schema.columns "
            "WHERE TABLE_SCHEMA = :schema AND TABLE_NAME = :name ORDER BY ORDINAL_POSITION"
        ),
        params,
    ).all()
    types = {c[0]: c[1] or c[2] for c in columns}
    keys = {c[0]: (c[5] or "").strip().upper() for c in columns}
    shown = None
    # Some Doris versions leave type or COLUMN_KEY empty in information_schema; SHOW FULL COLUMNS still has them.
    if columns and (not all(types.values()) or not any(keys.values())):
        quote = lambda value: "`" + value.replace("`", "``") + "`"  # noqa: E731
        try:
            shown = source.exec_driver_sql(f"SHOW FULL COLUMNS FROM {quote(schema)}.{quote(name)}").mappings().all()
            fallback_types = {str(row.get("Field") or row.get("field")): row.get("Type") or row.get("type") for row in shown}
            types = {key: value or fallback_types.get(key) or "" for key, value in types.items()}
        except Exception:
            shown = None
    if any(keys.values()):
        primary = _doris_primary_key(columns)
    elif shown:
        primary = _doris_fallback_primary_key(
            source, schema, name, columns, shown, is_view=(table[0] == "VIEW")
        )
    else:
        primary = []
    primary_set = set(primary)
    return {
        "name": name,
        "schema": schema,
        "kind": "view" if table[0] == "VIEW" else "table",
        "comment": table[1] or None,
        "primary_key": primary,
        "foreign_keys": [],
        "missing": False,
        "observed_at": observed_at,
        "columns": [
            {"name": c[0], "type": types[c[0]], "primary_key": c[0] in primary_set, "nullable": c[3] == "YES", "comment": c[4] or None}
            for c in columns
        ],
    }
