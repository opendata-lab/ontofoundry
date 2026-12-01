"""Visible source schemas and table listings, constrained by the connection configuration."""

from sqlalchemy import inspect, text

from ontofoundry_api.services.errors import ServiceError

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
    # Some Doris versions leave type or COLUMN_KEY empty in information_schema; SHOW FULL COLUMNS still has them.
    if columns and (not all(types.values()) or not any(keys.values())):
        quote = lambda value: "`" + value.replace("`", "``") + "`"  # noqa: E731
        try:
            shown = source.exec_driver_sql(f"SHOW FULL COLUMNS FROM {quote(schema)}.{quote(name)}").mappings().all()
            fallback_types = {str(row.get("Field") or row.get("field")): row.get("Type") or row.get("type") for row in shown}
            fallback_keys = {
                str(row.get("Field") or row.get("field")): str(row.get("Key") or row.get("key") or "").strip().upper()
                for row in shown
            }
            types = {key: value or fallback_types.get(key) or "" for key, value in types.items()}
            if not any(keys.values()):
                keys = {key: fallback_keys.get(key) or "" for key in keys}
        except Exception:
            pass
    primary = _doris_primary_key([(c[0], c[1], c[2], c[3], c[4], keys[c[0]]) for c in columns])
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
