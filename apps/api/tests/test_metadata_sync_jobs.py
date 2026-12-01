"""Background metadata sync: batches, progress, partial failure and retry (DS-12)."""

from contextlib import contextmanager
from uuid import uuid4

import sqlalchemy as sa

from ontofoundry_api.contracts.metadata_sync import SyncRequest
from ontofoundry_api.db_models import ConnectionRecord, MetadataSnapshotRecord
from ontofoundry_api.services import metadata_sync
from ontofoundry_api.services.demo import DEMO_WORKSPACE_ID
from ontofoundry_api.services.workspaces import DEV_USER_ID

ROOT = f"/api/v1/workspaces/{DEMO_WORKSPACE_ID}"


def source_database(tmp_path, tables):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'source.db'}")
    with engine.begin() as conn:
        for i in range(tables):
            conn.exec_driver_sql(f'CREATE TABLE fiction_{i:02d} (id INTEGER PRIMARY KEY, label TEXT)')
        conn.exec_driver_sql("CREATE VIEW fiction_view AS SELECT id FROM fiction_00")
    return engine


def install(client, monkeypatch, engine):
    opened = []

    @contextmanager
    def connect(item, settings, *, timeout_ms=None):
        opened.append(item.id)
        with engine.connect() as conn:
            yield conn

    monkeypatch.setattr(metadata_sync, "connect_readonly", connect)
    identity = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(
            ConnectionRecord(
                id=identity,
                workspace_id=str(DEMO_WORKSPACE_ID),
                name="虚构同步源" + identity[:4],
                kind="mysql",
                config_json={"database": ""},
                secret_encrypted="",
            )
        )
        db.commit()
    return identity, opened


def sync(client, connection_id, body):
    response = client.post(ROOT + f"/connections/{connection_id}/assets/sync-jobs", json=body, params={"schema_name": "main"})
    assert response.status_code == 202, response.text
    # TestClient runs background tasks before returning; read the finished job.
    job = client.get(ROOT + f"/connections/{connection_id}/assets/sync-jobs/{response.json()['id']}")
    assert job.status_code == 200, job.text
    return job.json()


def registered(client, connection_id):
    with client.app.state.session_factory() as db:
        record = db.get(MetadataSnapshotRecord, (connection_id, "main"))
        return {t["name"]: t for t in record.snapshot_json["tables"]} if record else {}


def test_full_sync_has_no_cap_and_runs_in_batches_with_one_connection_each(client, tmp_path, monkeypatch):
    engine = source_database(tmp_path, 44)
    connection_id, opened = install(client, monkeypatch, engine)
    job = sync(client, connection_id, {"scope": "all"})
    assert job["state"] == "succeeded"
    assert job["total"] == 45 and job["available"] == 45 and job["failed"] == 0
    assert [len(b["tables"]) for b in job["batches"]] == [20, 20, 5]
    # Inventory plus one source connection per batch, not one per table.
    assert len(opened) == 1 + 3
    tables = registered(client, connection_id)
    assert len(tables) == 45 and tables["fiction_view"]["kind"] == "view"
    assert tables["fiction_03"]["primary_key"] == ["id"]


def test_failed_tables_keep_successes_and_retry_only_reruns_failures(client, tmp_path, monkeypatch):
    engine = source_database(tmp_path, 3)
    connection_id, _ = install(client, monkeypatch, engine)
    real = metadata_sync.read_table
    broken = {"fiction_01"}

    def flaky(conn, schema, name, kind=None):
        if name in broken:
            raise RuntimeError("fictional permission error")
        return real(conn, schema, name, kind)

    monkeypatch.setattr(metadata_sync, "read_table", flaky)
    job = sync(client, connection_id, {"scope": "selected", "tables": ["fiction_00", "fiction_01", "fiction_02"]})
    assert job["state"] == "partial_failed" and job["available"] == 2 and job["failed"] == 1
    assert set(registered(client, connection_id)) == {"fiction_00", "fiction_02"}
    broken.clear()
    retried = client.post(ROOT + f"/connections/{connection_id}/assets/sync-jobs/{job['id']}/retry")
    assert retried.status_code == 202, retried.text
    job = client.get(ROOT + f"/connections/{connection_id}/assets/sync-jobs/{job['id']}").json()
    assert job["state"] == "succeeded" and job["available"] == 3
    assert job["batches"][0]["attempt"] == 2 and job["batches"][0]["history"]
    assert set(registered(client, connection_id)) == {"fiction_00", "fiction_01", "fiction_02"}


def test_interrupted_jobs_are_marked_retryable_on_restart(client, tmp_path, monkeypatch):
    engine = source_database(tmp_path, 1)
    connection_id, _ = install(client, monkeypatch, engine)
    with client.app.state.session_factory() as db:
        connection = db.get(ConnectionRecord, connection_id)
        job = metadata_sync.create_job(
            db, str(DEMO_WORKSPACE_ID), connection, "main", SyncRequest(scope="all"), DEV_USER_ID
        )
        job.state = "running"
        db.commit()
        metadata_sync.interrupt_jobs(db)
        db.refresh(job)
        assert job.state == "interrupted" and "可重试" in job.error


def test_retrying_an_older_full_job_does_not_remove_tables_registered_later(client, tmp_path, monkeypatch):
    engine = source_database(tmp_path, 2)
    connection_id, _ = install(client, monkeypatch, engine)
    real = metadata_sync.read_table
    broken = {"fiction_01"}

    def flaky(conn, schema, name, kind=None):
        if name in broken:
            raise RuntimeError("fictional timeout")
        return real(conn, schema, name, kind)

    monkeypatch.setattr(metadata_sync, "read_table", flaky)
    older = sync(client, connection_id, {"scope": "all"})
    assert older["state"] == "partial_failed"
    broken.clear()
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE fiction_new (id INTEGER PRIMARY KEY)")
    newer = sync(client, connection_id, {"scope": "all"})
    assert newer["state"] == "succeeded" and "fiction_new" in registered(client, connection_id)
    retried = client.post(ROOT + f"/connections/{connection_id}/assets/sync-jobs/{older['id']}/retry")
    assert retried.status_code == 202, retried.text
    tables = registered(client, connection_id)
    assert not tables["fiction_new"].get("missing")


def test_assets_keep_a_recorded_missing_table_missing(client, tmp_path, monkeypatch):
    engine = source_database(tmp_path, 2)
    connection_id, _ = install(client, monkeypatch, engine)
    sync(client, connection_id, {"scope": "all"})
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE fiction_01")
    sync(client, connection_id, {"scope": "all"})
    items = {t["name"]: t for t in client.get(ROOT + f"/connections/{connection_id}/assets", params={"schema_name": "main"}).json()["items"]}
    assert items["fiction_01"]["missing"] is True
    assert items["fiction_00"]["missing"] is False


def test_assets_expose_per_table_observation_and_keep_unselected_times(client, tmp_path, monkeypatch):
    engine = source_database(tmp_path, 2)
    connection_id, _ = install(client, monkeypatch, engine)
    sync(client, connection_id, {"scope": "all"})
    before = registered(client, connection_id)
    sync(client, connection_id, {"scope": "selected", "tables": ["fiction_00"]})
    response = client.get(ROOT + f"/connections/{connection_id}/assets", params={"schema_name": "main"}).json()
    items = {t["name"]: t for t in response["items"]}
    assert items["fiction_00"]["observed_at"] > before["fiction_00"]["observed_at"]
    assert items["fiction_01"]["observed_at"] == before["fiction_01"]["observed_at"]
    assert response["observed_at"] and len(items) == 3


def test_visible_schemas_respects_postgresql_allowlist_and_mysql_server_scope(monkeypatch):
    from types import SimpleNamespace

    from ontofoundry_api.services import metadata_catalog

    monkeypatch.setattr(metadata_catalog, "inspect", lambda _: SimpleNamespace(
        get_schema_names=lambda: ["fiction_sales", "fiction_crm", "information_schema"]
    ))
    source = object()
    postgres = SimpleNamespace(kind="postgresql", config_json={"schemas": ["fiction_sales", "fiction_hidden"]})
    assert metadata_catalog.visible_schemas(postgres, source) == ["fiction_sales"]
    postgres.config_json = {}
    assert metadata_catalog.visible_schemas(postgres, source) == ["fiction_crm", "fiction_sales", "information_schema"]
    mysql = SimpleNamespace(kind="mysql", config_json={"database": "fiction_crm"})
    assert metadata_catalog.visible_schemas(mysql, source) == ["fiction_crm", "fiction_sales"]


def test_table_rows_preview_reads_only_synced_tables_up_to_the_limit(client, tmp_path, monkeypatch):
    from ontofoundry_api.services import table_preview

    engine = source_database(tmp_path, 1)
    with engine.begin() as conn:
        for i in range(120):
            conn.exec_driver_sql(f"INSERT INTO fiction_00 (label) VALUES ('虚构{i}')")
    connection_id, _ = install(client, monkeypatch, engine)
    monkeypatch.setattr(table_preview, "connect_readonly", metadata_sync.connect_readonly)
    url = ROOT + f"/connections/{connection_id}/assets/rows"
    assert client.get(url, params={"table_name": "fiction_00", "schema_name": "main"}).json()["error"]["code"] == "TABLE_NOT_REGISTERED"
    sync(client, connection_id, {"scope": "selected", "tables": ["fiction_00"]})
    body = client.get(url, params={"table_name": "fiction_00", "schema_name": "main"}).json()
    assert body["columns"] == ["id", "label"] and body["limit"] == 100
    assert len(body["items"]) == 100 and body["items"][0]["label"] == "虚构0"
    assert client.get(url, params={"table_name": "fiction_view", "schema_name": "main"}).status_code == 404


def test_catalog_reads_stay_inside_the_configured_schemas(client, tmp_path, monkeypatch):
    from ontofoundry_api.services import table_preview

    engine = source_database(tmp_path, 1)
    connection_id, _ = install(client, monkeypatch, engine)
    monkeypatch.setattr(table_preview, "connect_readonly", metadata_sync.connect_readonly)
    with client.app.state.session_factory() as db:
        db.get(ConnectionRecord, connection_id).config_json = {"database": "", "schemas": ["main"]}
        db.add(MetadataSnapshotRecord(connection_id=connection_id, schema_name="fiction_hidden", snapshot_json={"tables": [{"name": "fiction_00", "columns": []}]}, changes_json=[]))
        db.commit()
    rows = client.get(ROOT + f"/connections/{connection_id}/assets/rows", params={"table_name": "fiction_00", "schema_name": "fiction_hidden"})
    assert rows.status_code == 403 and rows.json()["error"]["code"] == "SCHEMA_NOT_ALLOWED"
    job = client.post(ROOT + f"/connections/{connection_id}/assets/sync-jobs", params={"schema_name": "fiction_hidden"}, json={"scope": "all"})
    assert job.status_code == 403
    assert client.get(ROOT + f"/connections/{connection_id}/assets", params={"schema_name": "fiction_hidden"}).status_code == 403
    listed = client.get(ROOT + "/registered-tables").json()["items"]
    assert not [t for t in listed if t["connection_id"] == connection_id]


def test_binary_preview_values_are_hex():
    from ontofoundry_api.services.table_preview import preview_value

    assert preview_value(b"\xff\x00") == "0xff00" and preview_value(7) == 7


def test_doris_catalog_reads_filter_each_schema_explicitly():
    from ontofoundry_api.services.metadata_catalog import list_tables, read_doris_table

    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        conn.exec_driver_sql("ATTACH ':memory:' AS information_schema")
        conn.exec_driver_sql("CREATE TABLE information_schema.tables (TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, TABLE_COMMENT)")
        conn.exec_driver_sql("CREATE TABLE information_schema.columns (TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, DATA_TYPE, IS_NULLABLE, COLUMN_COMMENT, COLUMN_KEY, ORDINAL_POSITION)")
        conn.exec_driver_sql("INSERT INTO information_schema.tables VALUES ('fiction_main', 'orders', 'BASE TABLE', '虚构订单'), ('fiction_main', 'orders_view', 'VIEW', ''), ('fiction_archive', 'archived', 'BASE TABLE', '')")
        conn.exec_driver_sql("INSERT INTO information_schema.columns VALUES ('fiction_main', 'orders', 'amount', '', 'decimal', 'YES', '', 'DUP', 2), ('fiction_main', 'orders', 'id', 'bigint', 'bigint', 'NO', '编号', 'PRI', 1), ('fiction_archive', 'orders', 'other', 'int', 'int', 'YES', '', '', 1)")
        conn.info["source_kind"] = "doris"
        assert list_tables(conn, "fiction_main") == ["orders", "orders_view"]
        assert list_tables(conn, "fiction_archive") == ["archived"]
        table = read_doris_table(conn, "fiction_main", "orders", "2026-10-21T00:00:00")
        assert table["kind"] == "table" and table["comment"] == "虚构订单"
        assert [(c["name"], c["type"], c["nullable"], c["primary_key"]) for c in table["columns"]] == [("id", "bigint", False, True), ("amount", "decimal", True, False)]
        assert table["primary_key"] == ["id"]
        assert read_doris_table(conn, "fiction_main", "orders_view", "t")["kind"] == "view"
        assert read_doris_table(conn, "fiction_archive", "orders", "t")["missing"] is True


def _doris_engine(db_path, tables, columns):
    engine = sa.create_engine(f"sqlite:///{db_path}")

    @sa.event.listens_for(engine, "connect")
    def attach(dbapi, _):
        dbapi.execute('ATTACH DATABASE ? AS "information_schema"', (str(db_path.with_name("information_schema.db")),))

    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE information_schema.tables (TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE, TABLE_COMMENT)")
        conn.exec_driver_sql(
            "CREATE TABLE information_schema.columns "
            "(TABLE_SCHEMA, TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, DATA_TYPE, IS_NULLABLE, COLUMN_COMMENT, COLUMN_KEY, ORDINAL_POSITION)"
        )
        conn.execute(sa.text("INSERT INTO information_schema.tables VALUES (:s, :t, :kind, :c)"), tables)
        conn.execute(
            sa.text(
                "INSERT INTO information_schema.columns "
                "VALUES (:s, :t, :col, :ct, :dt, :null, :comment, :key, :pos)"
            ),
            columns,
        )
    return engine


def test_doris_unique_and_aggregate_models_report_primary_keys_while_duplicate_does_not(tmp_path):
    from ontofoundry_api.services.metadata_catalog import read_doris_table

    engine = _doris_engine(
        tmp_path / "doris_models.db",
        [
            {"s": "fiction_dw", "t": "uniq_orders", "kind": "BASE TABLE", "c": "唯一模型订单"},
            {"s": "fiction_dw", "t": "agg_daily_sales", "kind": "BASE TABLE", "c": "聚合日汇总"},
            {"s": "fiction_dw", "t": "dup_events", "kind": "BASE TABLE", "c": "明细日志"},
            {"s": "fiction_dw", "t": "compat_users", "kind": "BASE TABLE", "c": "兼容模式用户"},
        ],
        [
            {"s": "fiction_dw", "t": "uniq_orders", "col": "order_id", "ct": "bigint", "dt": "bigint", "null": "NO", "comment": "订单号", "key": "uni", "pos": 2},
            {"s": "fiction_dw", "t": "uniq_orders", "col": "tenant_id", "ct": "varchar(32)", "dt": "varchar", "null": "NO", "comment": "租户", "key": "UNI", "pos": 1},
            {"s": "fiction_dw", "t": "uniq_orders", "col": "amount", "ct": "decimal(12,2)", "dt": "decimal", "null": "YES", "comment": "金额", "key": "", "pos": 3},
            {"s": "fiction_dw", "t": "agg_daily_sales", "col": "store_id", "ct": "varchar(16)", "dt": "varchar", "null": "NO", "comment": "门店", "key": "AGG", "pos": 2},
            {"s": "fiction_dw", "t": "agg_daily_sales", "col": "stat_date", "ct": "date", "dt": "date", "null": "NO", "comment": "统计日期", "key": "AGG", "pos": 1},
            {"s": "fiction_dw", "t": "agg_daily_sales", "col": "gmv", "ct": "decimal(14,2)", "dt": "decimal", "null": "YES", "comment": "销售额", "key": "", "pos": 3},
            {"s": "fiction_dw", "t": "dup_events", "col": "event_time", "ct": "datetime", "dt": "datetime", "null": "NO", "comment": "时间", "key": "DUP", "pos": 1},
            {"s": "fiction_dw", "t": "dup_events", "col": "user_id", "ct": "bigint", "dt": "bigint", "null": "YES", "comment": "用户", "key": "DUP", "pos": 2},
            {"s": "fiction_dw", "t": "compat_users", "col": "id", "ct": "bigint", "dt": "bigint", "null": "NO", "comment": "主键", "key": "PRI", "pos": 1},
            {"s": "fiction_dw", "t": "compat_users", "col": "email", "ct": "varchar(120)", "dt": "varchar", "null": "NO", "comment": "邮箱", "key": "UNI", "pos": 2},
        ],
    )
    try:
        with engine.connect() as conn:
            conn.info["source_kind"] = "doris"

            uniq = read_doris_table(conn, "fiction_dw", "uniq_orders", "t")
            assert uniq["primary_key"] == ["tenant_id", "order_id"]
            assert [(c["name"], c["primary_key"]) for c in uniq["columns"]] == [
                ("tenant_id", True), ("order_id", True), ("amount", False),
            ]

            agg = read_doris_table(conn, "fiction_dw", "agg_daily_sales", "t")
            assert agg["primary_key"] == ["stat_date", "store_id"]
            assert [(c["name"], c["primary_key"]) for c in agg["columns"]] == [
                ("stat_date", True), ("store_id", True), ("gmv", False),
            ]

            dup = read_doris_table(conn, "fiction_dw", "dup_events", "t")
            assert dup["primary_key"] == []
            assert all(not c["primary_key"] for c in dup["columns"])

            # When MySQL-compatible metadata is enabled (PRI present), secondary UNI indexes stay non-PK.
            compat = read_doris_table(conn, "fiction_dw", "compat_users", "t")
            assert compat["primary_key"] == ["id"]
            assert [(c["name"], c["primary_key"]) for c in compat["columns"]] == [("id", True), ("email", False)]
    finally:
        engine.dispose()


def test_doris_sync_job_persists_unique_and_aggregate_keys_to_modeling_input(client, tmp_path, monkeypatch):
    import json

    from ontofoundry_api.services.dataset_sources import linked_table_details
    from ontofoundry_api.services.modeling_input import linked_tables_payload

    engine = _doris_engine(
        tmp_path / "doris_sync.db",
        [
            {"s": "fiction_dw", "t": "uniq_stores", "kind": "BASE TABLE", "c": "门店"},
            {"s": "fiction_dw", "t": "agg_sales", "kind": "BASE TABLE", "c": "日汇总"},
            {"s": "fiction_dw", "t": "dup_logs", "kind": "BASE TABLE", "c": "日志"},
        ],
        [
            {"s": "fiction_dw", "t": "uniq_stores", "col": "store_id", "ct": "varchar(32)", "dt": "varchar", "null": "NO", "comment": "门店编码", "key": "UNI", "pos": 1},
            {"s": "fiction_dw", "t": "uniq_stores", "col": "store_name", "ct": "varchar(80)", "dt": "varchar", "null": "NO", "comment": "门店名称", "key": "", "pos": 2},
            {"s": "fiction_dw", "t": "agg_sales", "col": "stat_date", "ct": "date", "dt": "date", "null": "NO", "comment": "日期", "key": "AGG", "pos": 1},
            {"s": "fiction_dw", "t": "agg_sales", "col": "amount", "ct": "decimal(12,2)", "dt": "decimal", "null": "YES", "comment": "金额", "key": "", "pos": 2},
            {"s": "fiction_dw", "t": "dup_logs", "col": "log_time", "ct": "datetime", "dt": "datetime", "null": "NO", "comment": "时间", "key": "DUP", "pos": 1},
        ],
    )

    @contextmanager
    def connect(item, settings, *, timeout_ms=None):
        with engine.connect() as conn:
            conn.info["source_kind"] = "doris"
            yield conn

    monkeypatch.setattr(metadata_sync, "connect_readonly", connect)
    connection_id = str(uuid4())
    with client.app.state.session_factory() as db:
        db.add(
            ConnectionRecord(
                id=connection_id,
                workspace_id=str(DEMO_WORKSPACE_ID),
                name="虚构分析Doris",
                kind="doris",
                config_json={"database": ""},
                secret_encrypted="",
            )
        )
        db.commit()

    try:
        response = client.post(
            ROOT + f"/connections/{connection_id}/assets/sync-jobs",
            json={"scope": "all"},
            params={"schema_name": "fiction_dw"},
        )
        assert response.status_code == 202, response.text
        job = client.get(ROOT + f"/connections/{connection_id}/assets/sync-jobs/{response.json()['id']}").json()
        assert job["state"] == "succeeded" and job["available"] == 3

        with client.app.state.session_factory() as db:
            details = linked_table_details(
                db,
                str(DEMO_WORKSPACE_ID),
                [
                    {"connection_id": connection_id, "schema_name": "fiction_dw", "table_name": name}
                    for name in ("uniq_stores", "agg_sales", "dup_logs")
                ],
            )
        _, payload_bytes = linked_tables_payload(details)
        payload = {t["table_name"]: t for t in json.loads(payload_bytes)["tables"]}
        assert payload["uniq_stores"]["primary_key"] == ["store_id"]
        assert payload["agg_sales"]["primary_key"] == ["stat_date"]
        assert payload["dup_logs"]["primary_key"] == []
    finally:
        engine.dispose()


def test_doris_falls_back_to_show_full_columns_for_blank_column_key(tmp_path):
    from ontofoundry_api.services.metadata_catalog import read_doris_table

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def mappings(self):
            return self

        def all(self):
            return self._rows

    class FakeDorisConn:
        def __init__(self, inner):
            self._inner = inner
            self.info = {"source_kind": "doris"}

        def execute(self, *args, **kwargs):
            return self._inner.execute(*args, **kwargs)

        def exec_driver_sql(self, sql):
            assert sql.startswith("SHOW FULL COLUMNS FROM")
            return FakeResult([
                {"Field": "order_id", "Type": "bigint(20)", "Key": "UNI"},
                {"Field": "amount", "Type": "decimalv3(10, 2)", "Key": ""},
            ])

    engine = _doris_engine(
        tmp_path / "doris_blank_key.db",
        [{"s": "fiction_dw", "t": "uniq_orders", "kind": "BASE TABLE", "c": "订单宽表"}],
        [
            {"s": "fiction_dw", "t": "uniq_orders", "col": "order_id", "ct": "bigint(20)", "dt": "bigint", "null": "NO", "comment": "订单号", "key": "", "pos": 1},
            {"s": "fiction_dw", "t": "uniq_orders", "col": "amount", "ct": "decimalv3(10, 2)", "dt": "decimalv3", "null": "YES", "comment": "金额", "key": "", "pos": 2},
        ],
    )
    try:
        with engine.connect() as raw:
            table = read_doris_table(FakeDorisConn(raw), "fiction_dw", "uniq_orders", "t")
            assert table["primary_key"] == ["order_id"]
            assert [(c["name"], c["primary_key"]) for c in table["columns"]] == [
                ("order_id", True),
                ("amount", False),
            ]
    finally:
        engine.dispose()


def test_doris_show_full_columns_yes_no_respects_table_model(tmp_path):
    """Official Doris SHOW FULL COLUMNS reports Key=YES/NO across all models;
    only UNIQUE/AGGREGATE/PRIMARY tables produce primary keys, never DUPLICATE."""
    from ontofoundry_api.services.metadata_catalog import read_doris_table

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def mappings(self):
            return self

        def all(self):
            return self._rows

        def first(self):
            return self._rows[0] if self._rows else None

    class FakeDorisConn:
        def __init__(self, inner, full_cols, ddls):
            self._inner = inner
            self._full_cols = full_cols
            self._ddls = ddls
            self.info = {"source_kind": "doris"}

        def execute(self, *args, **kwargs):
            return self._inner.execute(*args, **kwargs)

        def exec_driver_sql(self, sql):
            if sql.startswith("SHOW FULL COLUMNS FROM"):
                for name, rows in self._full_cols.items():
                    if f"`{name}`" in sql:
                        return FakeResult(rows)
            if sql.startswith("SHOW CREATE TABLE"):
                for name, ddl in self._ddls.items():
                    if f"`{name}`" in sql:
                        if isinstance(ddl, Exception):
                            raise ddl
                        return FakeResult([{"Table": name, "Create Table": ddl}])
            raise RuntimeError(f"unexpected sql: {sql}")

    engine = _doris_engine(
        tmp_path / "doris_yes_no.db",
        [
            {"s": "fiction_dw", "t": "t_agg", "kind": "BASE TABLE", "c": "聚合表"},
            {"s": "fiction_dw", "t": "t_agg_no_ddl", "kind": "BASE TABLE", "c": "无DDL权限聚合表"},
            {"s": "fiction_dw", "t": "t_uniq", "kind": "BASE TABLE", "c": "唯一模型表"},
            {"s": "fiction_dw", "t": "t_dup", "kind": "BASE TABLE", "c": "明细排序表"},
            {"s": "fiction_dw", "t": "t_dup_no_ddl", "kind": "BASE TABLE", "c": "无DDL权限明细表"},
        ],
        [
            {"s": "fiction_dw", "t": "t_agg", "col": "k1", "ct": "tinyint", "dt": "tinyint", "null": "YES", "comment": "", "key": "", "pos": 1},
            {"s": "fiction_dw", "t": "t_agg", "col": "k2", "ct": "decimalv3(10, 2)", "dt": "decimalv3", "null": "YES", "comment": "", "key": "", "pos": 2},
            {"s": "fiction_dw", "t": "t_agg", "col": "v1", "ct": "char(10)", "dt": "char", "null": "YES", "comment": "", "key": "", "pos": 3},
            {"s": "fiction_dw", "t": "t_agg", "col": "v2", "ct": "int", "dt": "int", "null": "YES", "comment": "", "key": "", "pos": 4},
            {"s": "fiction_dw", "t": "t_agg_no_ddl", "col": "k1", "ct": "tinyint", "dt": "tinyint", "null": "YES", "comment": "", "key": "", "pos": 1},
            {"s": "fiction_dw", "t": "t_agg_no_ddl", "col": "k2", "ct": "decimalv3(10, 2)", "dt": "decimalv3", "null": "YES", "comment": "", "key": "", "pos": 2},
            {"s": "fiction_dw", "t": "t_agg_no_ddl", "col": "v1", "ct": "char(10)", "dt": "char", "null": "YES", "comment": "", "key": "", "pos": 3},
            {"s": "fiction_dw", "t": "t_uniq", "col": "tenant_id", "ct": "bigint", "dt": "bigint", "null": "NO", "comment": "", "key": "", "pos": 1},
            {"s": "fiction_dw", "t": "t_uniq", "col": "order_id", "ct": "bigint", "dt": "bigint", "null": "NO", "comment": "", "key": "", "pos": 2},
            {"s": "fiction_dw", "t": "t_uniq", "col": "amount", "ct": "decimalv3(10, 2)", "dt": "decimalv3", "null": "YES", "comment": "", "key": "", "pos": 3},
            {"s": "fiction_dw", "t": "t_dup", "col": "event_date", "ct": "datev2", "dt": "datev2", "null": "NO", "comment": "", "key": "", "pos": 1},
            {"s": "fiction_dw", "t": "t_dup", "col": "event_id", "ct": "bigint", "dt": "bigint", "null": "NO", "comment": "", "key": "", "pos": 2},
            {"s": "fiction_dw", "t": "t_dup_no_ddl", "col": "event_date", "ct": "datev2", "dt": "datev2", "null": "NO", "comment": "", "key": "", "pos": 1},
            {"s": "fiction_dw", "t": "t_dup_no_ddl", "col": "event_id", "ct": "bigint", "dt": "bigint", "null": "NO", "comment": "", "key": "", "pos": 2},
        ],
    )
    agg_rows = [
        {"Field": "k1", "Type": "tinyint", "Key": "YES", "Extra": ""},
        {"Field": "k2", "Type": "decimalv3(10, 2)", "Key": "YES", "Extra": ""},
        {"Field": "v1", "Type": "char(10)", "Key": "NO", "Extra": "REPLACE"},
        {"Field": "v2", "Type": "int", "Key": "NO", "Extra": "SUM"},
    ]
    full_cols = {
        "t_agg": agg_rows,
        "t_agg_no_ddl": agg_rows[:3],
        "t_uniq": [
            {"Field": "tenant_id", "Type": "bigint", "Key": "YES", "Extra": ""},
            {"Field": "order_id", "Type": "bigint", "Key": "YES", "Extra": ""},
            {"Field": "amount", "Type": "decimalv3(10, 2)", "Key": "NO", "Extra": ""},
        ],
        "t_dup": [
            {"Field": "event_date", "Type": "datev2", "Key": "YES", "Extra": ""},
            {"Field": "event_id", "Type": "bigint", "Key": "NO", "Extra": ""},
        ],
        "t_dup_no_ddl": [
            {"Field": "event_date", "Type": "datev2", "Key": "YES", "Extra": ""},
            {"Field": "event_id", "Type": "bigint", "Key": "NO", "Extra": ""},
        ],
    }
    ddls = {
        "t_agg": "CREATE TABLE `t_agg` (`k1` tinyint, `k2` decimalv3(10, 2), `v1` char(10) REPLACE, `v2` int SUM) ENGINE=OLAP AGGREGATE KEY(`k1`, `k2`)",
        "t_agg_no_ddl": PermissionError("SHOW CREATE TABLE denied"),
        "t_uniq": "CREATE TABLE `t_uniq` (`tenant_id` bigint, `order_id` bigint, `amount` decimalv3(10, 2)) ENGINE=OLAP UNIQUE KEY(`tenant_id`, `order_id`)",
        "t_dup": "CREATE TABLE `t_dup` (`event_date` datev2, `event_id` bigint) ENGINE=OLAP DUPLICATE KEY(`event_date`)",
        "t_dup_no_ddl": PermissionError("SHOW CREATE TABLE denied"),
    }
    try:
        with engine.connect() as raw:
            conn = FakeDorisConn(raw, full_cols, ddls)
            assert read_doris_table(conn, "fiction_dw", "t_agg", "t")["primary_key"] == ["k1", "k2"]
            assert read_doris_table(conn, "fiction_dw", "t_agg_no_ddl", "t")["primary_key"] == ["k1", "k2"]
            assert read_doris_table(conn, "fiction_dw", "t_uniq", "t")["primary_key"] == ["tenant_id", "order_id"]
            assert read_doris_table(conn, "fiction_dw", "t_dup", "t")["primary_key"] == []
            assert read_doris_table(conn, "fiction_dw", "t_dup_no_ddl", "t")["primary_key"] == []
    finally:
        engine.dispose()


def test_doris_describe_all_and_comment_containing_unique_key(tmp_path):
    """DESCRIBE ALL reads structured IndexKeysType (ignoring rollups/comments),
    and DDL fallback strips column comments so DUPLICATE KEY tables never false-positive."""
    from ontofoundry_api.services.metadata_catalog import read_doris_table

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def mappings(self):
            return self

        def all(self):
            return self._rows

        def first(self):
            return self._rows[0] if self._rows else None

    class FakeDorisConn:
        def __init__(self, inner, desc_all, full_cols, ddls):
            self._inner = inner
            self._desc_all = desc_all
            self._full_cols = full_cols
            self._ddls = ddls
            self.info = {"source_kind": "doris"}

        def execute(self, *args, **kwargs):
            return self._inner.execute(*args, **kwargs)

        def exec_driver_sql(self, sql):
            if sql.startswith("DESCRIBE "):
                for name, rows in self._desc_all.items():
                    if f"`{name}`" in sql:
                        if isinstance(rows, Exception):
                            raise rows
                        return FakeResult(rows)
            if sql.startswith("SHOW FULL COLUMNS FROM"):
                for name, rows in self._full_cols.items():
                    if f"`{name}`" in sql:
                        return FakeResult(rows)
            if sql.startswith("SHOW CREATE TABLE"):
                for name, ddl in self._ddls.items():
                    if f"`{name}`" in sql:
                        return FakeResult([{"Table": name, "Create Table": ddl}])
            raise RuntimeError(f"unexpected sql: {sql}")

    engine = _doris_engine(
        tmp_path / "doris_desc_all.db",
        [
            {"s": "fiction_dw", "t": "t_desc_agg", "kind": "BASE TABLE", "c": "结构化聚合表"},
            {"s": "fiction_dw", "t": "t_desc_dup", "kind": "BASE TABLE", "c": "结构化明细表"},
            {"s": "fiction_dw", "t": "t_dup_comment", "kind": "BASE TABLE", "c": "注释含UNIQUE关键字的明细表"},
        ],
        [
            {"s": "fiction_dw", "t": "t_desc_agg", "col": "k1", "ct": "int", "dt": "int", "null": "NO", "comment": "", "key": "", "pos": 1},
            {"s": "fiction_dw", "t": "t_desc_agg", "col": "k2", "ct": "varchar(32)", "dt": "varchar", "null": "NO", "comment": "", "key": "", "pos": 2},
            {"s": "fiction_dw", "t": "t_desc_agg", "col": "v1", "ct": "bigint", "dt": "bigint", "null": "YES", "comment": "", "key": "", "pos": 3},
            {"s": "fiction_dw", "t": "t_desc_dup", "col": "order_id", "ct": "bigint", "dt": "bigint", "null": "NO", "comment": "旧版使用 UNIQUE KEY(order_id)", "key": "", "pos": 1},
            {"s": "fiction_dw", "t": "t_desc_dup", "col": "payload", "ct": "string", "dt": "string", "null": "YES", "comment": "", "key": "", "pos": 2},
            {"s": "fiction_dw", "t": "t_dup_comment", "col": "order_id", "ct": "bigint", "dt": "bigint", "null": "NO", "comment": "旧版使用 UNIQUE KEY(order_id)", "key": "", "pos": 1},
            {"s": "fiction_dw", "t": "t_dup_comment", "col": "payload", "ct": "string", "dt": "string", "null": "YES", "comment": "", "key": "", "pos": 2},
        ],
    )
    desc_all = {
        "t_desc_agg": [
            {"IndexName": "t_desc_agg", "IndexKeysType": "AGG_KEYS", "Field": "k1", "Key": "true", "Visible": "true"},
            {"IndexName": "", "IndexKeysType": "", "Field": "k2", "Key": "true", "Visible": "true"},
            {"IndexName": "", "IndexKeysType": "", "Field": "v1", "Key": "false", "Visible": "true"},
            {"IndexName": "", "IndexKeysType": "", "Field": "", "Key": "", "Visible": ""},
            {"IndexName": "mv_rollup", "IndexKeysType": "AGG_KEYS", "Field": "v1", "Key": "true", "Visible": "true"},
        ],
        "t_desc_dup": [
            {"IndexName": "t_desc_dup", "IndexKeysType": "DUP_KEYS", "Field": "order_id", "Key": "true", "Visible": "true"},
            {"IndexName": "", "IndexKeysType": "", "Field": "payload", "Key": "false", "Visible": "true"},
        ],
        "t_dup_comment": RuntimeError("DESCRIBE ALL unsupported"),
    }
    full_cols = {
        "t_desc_agg": [],
        "t_desc_dup": [],
        "t_dup_comment": [
            {"Field": "order_id", "Type": "bigint", "Key": "YES", "Extra": ""},
            {"Field": "payload", "Type": "string", "Key": "NO", "Extra": ""},
        ],
    }
    ddls = {
        "t_dup_comment": (
            "CREATE TABLE `t_dup_comment` (\n"
            "  `order_id` bigint NOT NULL COMMENT '旧版使用 UNIQUE KEY(order_id)',\n"
            "  `payload` string NULL COMMENT 'AGGREGATE KEY(payload)'\n"
            ") ENGINE=OLAP\n"
            "DUPLICATE KEY(`order_id`)\n"
            "COMMENT '说明里也有 UNIQUE KEY(order_id)'"
        ),
    }
    try:
        with engine.connect() as raw:
            conn = FakeDorisConn(raw, desc_all, full_cols, ddls)
            assert read_doris_table(conn, "fiction_dw", "t_desc_agg", "t")["primary_key"] == ["k1", "k2"]
            assert read_doris_table(conn, "fiction_dw", "t_desc_dup", "t")["primary_key"] == []
            assert read_doris_table(conn, "fiction_dw", "t_dup_comment", "t")["primary_key"] == []
    finally:
        engine.dispose()
