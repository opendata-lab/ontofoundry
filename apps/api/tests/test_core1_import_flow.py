"""Real import HTTP lifecycle: preview, direct draft write via draft_writes, and normal publication."""

import hashlib
import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from core1_fixtures import EXAMPLES_DIR, example_names
from dataset_binding import bind_datasets
from sqlalchemy import select
from test_core1_ossie_import import dataset, document, entity, expression, ontology_map

from ontofoundry_api.db_models import (
    ChangeEventRecord,
    ImportRecord,
    MaterialRecord,
    ModelingSessionRecord,
    ProposalBatchRecord,
)


@pytest.fixture
def space(client):
    response = client.post(
        "/api/v1/workspaces",
        json={
            "name": "虚构导入" + uuid4().hex[:8],
            "slug": "fiction-import-" + uuid4().hex[:8],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def import_root(wid, adapter="ontofoundry-core-1"):
    return f"/api/v1/workspaces/{wid}/imports/{adapter}"


def prepare_sources(client, wid, raw, adapter):
    from dataset_binding import _connection, _register

    from ontofoundry_api.adapters.base import ImportContext
    from ontofoundry_api.db_models import ConnectionRecord
    from ontofoundry_api.services.dataset_sql import parse_query, physical_tables
    from ontofoundry_api.services.imports import adapter_for

    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    translated = adapter_for(adapter).import_document(raw, ImportContext(UUID(wid)))
    datasets = translated.model.model_dump(mode="json")["datasets"]
    bind_datasets(client, {"datasets": datasets}, wid)
    names = {}
    with client.app.state.session_factory() as db:
        for ds in datasets:
            if ds["source_kind"] == "query":
                kind = {
                    "postgres": "postgresql",
                    "mysql": "mysql",
                    "doris": "mysql",
                }.get(ds.get("dialect"), "postgresql")
                connection = _connection(db, wid, kind)
                ds["connection_id"] = connection.id
                for ref in physical_tables(parse_query(ds["query_sql"], kind)):
                    _register(
                        db,
                        connection,
                        ref.schema or ds.get("schema_name") or "public",
                        ref.name,
                        ds["columns"],
                    )
            connection = db.get(ConnectionRecord, ds.get("connection_id"))
            if connection:
                names[ds["id"]] = connection.name
        db.commit()
    if data.get("format") == "ontofoundry" and "draft" in data:
        data["connection_names"] = names
        return json.dumps(data, ensure_ascii=False).encode()
    return raw


def preview(client, wid, raw, adapter="ontofoundry-core-1", *, prepare=True):
    if prepare:
        raw = prepare_sources(client, wid, raw, adapter)
    response = client.post(import_root(wid, adapter) + "?name=fiction.json", content=raw)
    assert response.status_code == 201, response.text
    return response.json()


def confirm(client, wid, p, **overrides):
    return client.post(
        import_root(wid, p["adapter"]) + f"/{p['import_id']}/confirm",
        json={
            "content_sha256": p["content_sha256"],
            "expected_current_version_id": p["base_version_id"],
            "idempotency_key": "fiction-confirm-0001",
            **overrides,
        },
    )


def session(client, wid, sid):
    return client.get(f"/api/v1/workspaces/{wid}/sessions/{sid}").json()


def _changes(client, import_id):
    with client.app.state.session_factory() as db:
        record = db.get(ImportRecord, import_id)
        return [
            (c["target_kind"], c.get("field_changes") or c.get("after"))
            for c in record.preview_json["changes"]
        ]


def bind_imported_datasets(client, wid, sid):
    """Bind any unbound table datasets in the session draft via normal element save."""
    current = session(client, wid, sid)
    for ds in list(current["draft"].get("datasets", [])):
        if ds.get("connection_id") or ds.get("source_kind", "table") != "table":
            continue
        bound = bind_datasets(client, {"datasets": [dict(ds)]}, wid)["datasets"][0]
        next_draft = {
            **current["draft"],
            "datasets": [
                bound if d["id"] == ds["id"] else d for d in current["draft"]["datasets"]
            ],
        }
        payload = {
            "target_kind": "dataset",
            "target_id": ds["id"],
            "expected_session_revision": current["revision"],
            "draft": next_draft,
        }
        impact = client.post(
            f"/api/v1/workspaces/{wid}/sessions/{sid}/element-saves/preview",
            json=payload,
        )
        assert impact.status_code == 200, impact.text
        affected = [
            {k: v for k, v in item.items() if k != "reason"}
            for item in impact.json()["affected_items"]
        ]
        response = client.post(
            f"/api/v1/workspaces/{wid}/sessions/{sid}/element-saves",
            json={**payload, "affected_items": affected},
        )
        assert response.status_code == 200, response.text
        current = response.json()
    return current


def publish(client, wid, current):
    root = f"/api/v1/workspaces/{wid}/sessions/{current['id']}"
    response = client.post(
        root + "/publish-preview", json={"expected_session_revision": current["revision"]}
    )
    assert response.status_code == 200, response.text
    p = response.json()
    response = client.post(
        root + "/publish",
        json={
            "expected_session_revision": current["revision"],
            "expected_current_version_id": p["current_version_id"],
            "expected_merged_snapshot_sha256": p["merged_snapshot_sha256"],
            "expected_instance_change_sequence": p["instance_change_sequence"],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("name", example_names())
def test_thirteen_native_files_preview_confirm_draft_publish(client, space, name):
    fixture = json.loads((EXAMPLES_DIR / (name + ".json")).read_bytes())
    # Server-wide MySQL/Doris connections cannot supply an implicit library.
    # Keep it explicit before asserting that importing the same file is a no-op.
    for raw_dataset in fixture["draft"].get("datasets", []):
        if (
            raw_dataset.get("dialect") in {"mysql", "doris"}
            and raw_dataset.get("source_kind", "table") == "table"
            and not raw_dataset.get("schema_name")
        ):
            raw_dataset["schema_name"] = "fiction"
    raw = prepare_sources(
        client, space, json.dumps(fixture, ensure_ascii=False).encode(), "ontofoundry-core-1"
    )
    p = preview(client, space, raw)
    assert not p["document_error"]
    assert not p["proposal_summary"]["blocked"]
    assert "completion" not in p
    assert client.get(f"/api/v1/workspaces/{space}/sessions").json()["items"] == []
    with client.app.state.session_factory() as db:
        assert db.scalar(select(ProposalBatchRecord.id)) is None
        record = db.get(ImportRecord, p["import_id"])
        material = db.get(MaterialRecord, p["material_id"])
        assert record.raw_sha256 == hashlib.sha256(raw).hexdigest()
        formatted = client.app.state.settings.data_dir / space / (material.sha256 + ".md")
        assert material.sha256 == hashlib.sha256(formatted.read_bytes()).hexdigest()
        assert (
            raw == (client.app.state.settings.data_dir / record.raw_artifact).read_bytes()
        )
    response = confirm(client, space, p)
    assert response.status_code == 200, response.text
    result = response.json()
    expected_count = p["proposal_summary"]["create"] + p["proposal_summary"]["update"]
    assert result["written_count"] == expected_count
    assert "batch_id" not in result
    assert confirm(client, space, p).json() == result

    current = session(client, space, result["session_id"])
    assert current["import_source"] == {
        "adapter": p["adapter"],
        "report_id": p["import_id"],
    }
    assert current["pending_proposal_count"] == 0
    assert current["unpublished_change_count"] == expected_count
    with client.app.state.session_factory() as db:
        assert (
            len(
                list(
                    db.scalars(
                        select(ModelingSessionRecord).where(
                            ModelingSessionRecord.workspace_id == space
                        )
                    )
                )
            )
            == 1
        )
        assert db.scalar(select(ProposalBatchRecord.id)) is None
        record = db.get(ImportRecord, p["import_id"])
        assert record.batch_id is None
        events = list(
            db.scalars(
                select(ChangeEventRecord).where(
                    ChangeEventRecord.session_id == result["session_id"]
                )
            )
        )
        assert len(events) == expected_count
        assert all(
            e.actor_kind == "import" and e.subject == "draft" and e.action == "added"
            for e in events
        )

    manual_before = [
        e
        for c in json.loads(raw)["draft"].values()
        if isinstance(c, list)
        for item in c
        if isinstance(item, dict)
        for e in item.get("evidence", [])
        if e["kind"] == "manual"
    ]
    manual_after = [
        e
        for c in current["draft"].values()
        if isinstance(c, list)
        for item in c
        if isinstance(item, dict)
        for e in item.get("evidence", [])
        if e["kind"] == "manual"
    ]
    assert manual_before == manual_after

    ready = bind_imported_datasets(client, space, result["session_id"])
    publish(client, space, ready)
    again = preview(client, space, raw)
    assert (
        not again["proposal_summary"]["create"]
        and not again["proposal_summary"]["update"]
    ), _changes(client, again["import_id"])
    reopened = client.get(import_root(space) + "/" + p["import_id"]).json()
    assert reopened["report"] == p["report"]
    assert reopened["confirmed"]["session_id"] == result["session_id"]


@pytest.mark.parametrize(
    ("file", "complete"), [("storybook-lending", True), ("library-lending", False)]
)
def test_original_ossie_examples_write_draft_and_surface_missing_bindings(
    client, space, file, complete
):
    raw = (
        Path(__file__).parent / f"fixtures/ossie_synthetic/{file}.ossie.json"
    ).read_bytes()
    p = preview(client, space, raw, "ossie")
    assert p["adapter"] == "ossie-0.2" and not p["document_error"]
    response = confirm(client, space, p)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["written_count"] == p["proposal_summary"]["create"]
    with client.app.state.session_factory() as db:
        assert db.scalar(select(ProposalBatchRecord.id)) is None
    current = session(client, space, result["session_id"])
    assert current["draft"]["object_types"]
    assert (
        client.get(import_root(space, "ossie") + "/" + p["import_id"]).json()["report"]
        == p["report"]
    )
    if complete:
        ready = bind_imported_datasets(client, space, result["session_id"])
        publish(client, space, ready)
        return
    # Missing logical keys and unmapped properties still land in the draft,
    # while completeness issues are returned on confirm and block publishing.
    issue_codes = {i["code"] for i in result["issues"]}
    assert "LOGICAL_KEY_MISSING" in issue_codes
    assert "PROPERTY_UNBOUND" in issue_codes
    assert any("fable_volume：来源逻辑键待补全" in i["message"] for i in result["issues"])
    publish_issues = client.get(
        f"/api/v1/workspaces/{space}/sessions/{current['id']}/publish-issues"
    )
    assert publish_issues.status_code == 200, publish_issues.text
    assert not publish_issues.json()["publishable"]
    assert any(
        "fable_volume：来源逻辑键待补全" in item["message"]
        for item in publish_issues.json()["issues"]
    )


def count_document():
    return document(
        entity("fiction_order"),
        ontology_mappings=[
            ontology_map(
                [dataset("orders")],
                name="fiction_scope",
                metrics=[{"name": "order_count", "expression": expression("COUNT(*)")}],
            )
        ],
    )


def test_ossie_unconvertible_entry_stays_in_report_and_missing_binding_writes_draft(
    client, space
):
    raw = json.dumps(count_document()).encode()
    # Do not pre-bind connections: unbound datasets still write to draft with issues.
    p = preview(client, space, raw, "ossie-0.2", prepare=False)
    assert not p["document_error"]
    assert any(
        i["outcome"] == "error" and i["construct"] == "Metric"
        for i in p["report"]["issues"]
    )
    assert p["proposal_summary"]["create"] >= 2

    response = confirm(client, space, p)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["written_count"] == p["proposal_summary"]["create"]
    assert any(i["code"] == "CONNECTION_UNBOUND" for i in result["issues"])

    current = session(client, space, result["session_id"])
    assert any(o["name"] == "fiction_order" for o in current["draft"]["object_types"])
    assert any(d["name"] == "orders" for d in current["draft"]["datasets"])
    # Unconvertible COUNT(*) metric stays only in the conversion report.
    assert current["draft"]["metrics"] == []

    # Dedicated completion endpoint is removed.
    removed = client.post(
        import_root(space, p["adapter"]) + f"/{p['import_id']}/completions",
        json={},
    )
    assert removed.status_code == 404

    reopened = client.get(import_root(space, p["adapter"]) + "/" + p["import_id"]).json()
    assert reopened["report"] == p["report"]
    assert reopened["confirmed"] == result


def test_native_name_swap_writes_atomic_group_and_rewrites_rule_in_draft(client, space):
    from test_core1_import_matching import graph, object_type

    alpha, beta = object_type("alpha"), object_type("beta")
    prop_id = str(uuid4())
    base_draft = graph(alpha, beta).model_dump(mode="json")
    base_draft["properties"] = [
        {
            "id": prop_id,
            "display_name": "标签",
            "name": "label",
            "owner_type_id": alpha["id"],
            "value_kind": "string",
        }
    ]
    base_draft["rules"] = [
        {
            "id": str(uuid4()),
            "display_name": "标签规则",
            "name": "label_rule",
            "owner_kind": "object_type",
            "owner_id": alpha["id"],
            "rule_kind": "constraint",
            "expression": "alpha.label <> 'alpha.label'",
        }
    ]
    base_doc = {
        "format": "ontofoundry",
        "schema_version": "core-1",
        "exported_at": "2026-10-18T00:00:00Z",
        "draft": base_draft,
    }
    initial = preview(client, space, json.dumps(base_doc).encode())
    first = confirm(client, space, initial).json()
    publish(client, space, session(client, space, first["session_id"]))

    swapped_doc = {
        **base_doc,
        "draft": graph(
            {**alpha, "display_name": "beta", "name": "beta"},
            {**beta, "display_name": "alpha", "name": "alpha"},
        ).model_dump(mode="json"),
    }
    p = preview(client, space, json.dumps(swapped_doc).encode())
    assert not p["proposal_summary"]["blocked"]
    result = confirm(client, space, p).json()
    current = session(client, space, result["session_id"])
    assert current["draft"]["rules"][0]["expression"] == "beta.label <> 'alpha.label'"
    with client.app.state.session_factory() as db:
        events = list(
            db.scalars(
                select(ChangeEventRecord).where(
                    ChangeEventRecord.session_id == result["session_id"]
                )
            )
        )
        by_target = {e.target_id: e for e in events}
        assert by_target[alpha["id"]].atomic_group_id is not None
        assert by_target[alpha["id"]].atomic_group_id == by_target[beta["id"]].atomic_group_id


@pytest.mark.parametrize("raw", [b"", b'{"ontology":', b'{"format":"wrong"}'])
def test_file_error_cannot_confirm_but_report_is_reopenable(client, space, raw):
    p = preview(client, space, raw)
    assert p["document_error"]
    assert confirm(client, space, p).status_code == 422
    assert client.get(import_root(space) + "/" + p["import_id"]).status_code == 200
    assert client.get(f"/api/v1/workspaces/{space}/sessions").json()["items"] == []


def test_changed_head_and_tampered_hash_do_not_create_session(client, space):
    raw = (EXAMPLES_DIR / "01-basic-sales.json").read_bytes()
    first = preview(client, space, raw)
    second = preview(client, space, raw)
    result = confirm(client, space, first).json()
    publish(client, space, bind_imported_datasets(client, space, result["session_id"]))
    response = confirm(client, space, second)
    assert (
        response.status_code == 409
        and response.json()["error"]["code"] == "IMPORT_BASE_CHANGED"
    )
    third = preview(client, space, raw)
    response = confirm(client, space, third, content_sha256="0" * 64)
    assert response.status_code == 409
    assert len(client.get(f"/api/v1/workspaces/{space}/sessions").json()["items"]) == 1


def test_tampered_artifacts_and_stored_preview_are_rejected(client, space):
    raw = (EXAMPLES_DIR / "01-basic-sales.json").read_bytes()
    p = preview(client, space, raw)
    with client.app.state.session_factory() as db:
        record = db.get(ImportRecord, p["import_id"])
        path = client.app.state.settings.data_dir / record.raw_artifact
        path.write_bytes(b"{}")
    response = confirm(client, space, p)
    assert (
        response.status_code == 409
        and response.json()["error"]["code"] == "IMPORT_ARTIFACT_CHANGED"
    )
    p = preview(client, space, raw)
    with client.app.state.session_factory() as db:
        record = db.get(ImportRecord, p["import_id"])
        record.preview_json = {**record.preview_json, "changes": []}
        db.commit()
    assert confirm(client, space, p).json()["error"]["code"] == "IMPORT_CONTENT_CHANGED"


def test_reports_are_workspace_scoped_and_bearer_management_is_denied(client, space):
    p = preview(client, space, b"{}")
    other = client.post(
        "/api/v1/workspaces",
        json={"name": "虚构隔离" + uuid4().hex[:8], "slug": "fiction-" + uuid4().hex[:8]},
    ).json()["id"]
    assert client.get(import_root(other) + "/" + p["import_id"]).status_code == 404
    assert (
        client.get(import_root(space, "no-such-adapter") + "/" + p["import_id"]).status_code
        == 404
    )
    assert (
        client.post(
            import_root(space) + "?name=fiction.json",
            content=b"{}",
            headers={"authorization": "Bearer fiction"},
        ).status_code
        == 401
    )


def test_nonmember_cannot_preview_read_or_confirm(client, space):
    from ontofoundry_api.api.auth import Principal, current_principal

    p = preview(client, space, (EXAMPLES_DIR / "01-basic-sales.json").read_bytes())
    client.app.dependency_overrides[current_principal] = lambda: Principal(
        id=str(uuid4()), username="fictional-outsider", display_name="虚构访客", email=None
    )
    try:
        assert client.get(import_root(space) + "/" + p["import_id"]).status_code == 404
        assert confirm(client, space, p).status_code == 403
        assert (
            client.post(
                import_root(space) + "?name=fiction.json", content=b"{}"
            ).status_code
            == 403
        )
    finally:
        client.app.dependency_overrides.clear()


def test_concurrent_confirm_creates_exactly_one_session(client, space):
    from concurrent.futures import ThreadPoolExecutor

    p = preview(client, space, (EXAMPLES_DIR / "01-basic-sales.json").read_bytes())
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: confirm(client, space, p), range(2)))
    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    assert responses[0].json() == responses[1].json()
    assert len(client.get(f"/api/v1/workspaces/{space}/sessions").json()["items"]) == 1


def test_ossie_alias_rejects_legacy_replace_and_publish_options(client, space):
    response = client.post(
        import_root(space, "ossie") + "?name=fiction.json&mode=replace&publish=true",
        content=json.dumps(count_document()).encode(),
    )
    assert (
        response.status_code == 422
        and response.json()["error"]["code"] == "IMPORT_OPTIONS_UNSUPPORTED"
    )
    assert client.get(f"/api/v1/workspaces/{space}/sessions").json()["items"] == []


def test_native_import_preserves_manual_evidence_and_allows_description_update_reimport(
    client, space
):
    from test_core1_import_matching import graph, object_type

    original_evidence = {
        "kind": "manual",
        "id": str(uuid4()),
        "note": "虚构业务负责人已核对口径",
        "created_by": "fictional-original-author",
        "created_at": "2026-10-18T00:00:00Z",
    }
    obj = {
        **object_type("fiction_contract"),
        "description": "初版说明",
        "evidence": [original_evidence],
    }
    doc = {
        "format": "ontofoundry",
        "schema_version": "core-1",
        "exported_at": "2026-10-18T00:00:00Z",
        "draft": graph(obj).model_dump(mode="json"),
    }
    first_preview = preview(client, space, json.dumps(doc, ensure_ascii=False).encode())
    first_confirm = confirm(client, space, first_preview)
    assert first_confirm.status_code == 200, first_confirm.text
    first_session = session(client, space, first_confirm.json()["session_id"])
    assert first_session["draft"]["object_types"][0]["evidence"] == [original_evidence]
    publish(client, space, first_session)

    # Re-import with only description changed: original manual evidence must stay
    # intact and never trigger "已保存的人工证据不能修改".
    updated_doc = {
        **doc,
        "draft": graph({**obj, "description": "修订后的说明"}).model_dump(mode="json"),
    }
    second_preview = preview(
        client, space, json.dumps(updated_doc, ensure_ascii=False).encode()
    )
    assert not second_preview["proposal_summary"]["blocked"]
    assert second_preview["proposal_summary"]["update"] == 1
    second_confirm = confirm(client, space, second_preview)
    assert second_confirm.status_code == 200, second_confirm.text
    second_session = session(client, space, second_confirm.json()["session_id"])
    updated_obj = second_session["draft"]["object_types"][0]
    assert updated_obj["description"] == "修订后的说明"
    assert updated_obj["evidence"] == [original_evidence]


def test_confirm_replay_uses_actual_written_count_and_scopes_issues_to_import(
    client, space
):
    from test_core1_import_matching import graph, object_type

    obj = {**object_type("fiction_parcel"), "tags": ["alpha", "beta"]}
    doc = {
        "format": "ontofoundry",
        "schema_version": "core-1",
        "exported_at": "2026-10-18T00:00:00Z",
        "draft": graph(obj).model_dump(mode="json"),
    }
    first_preview = preview(client, space, json.dumps(doc, ensure_ascii=False).encode())
    first_result = confirm(client, space, first_preview).json()
    publish(client, space, session(client, space, first_result["session_id"]))

    # Tag order swap is reported by strict_equal in preview, but canonicalized to
    # a no-op by draft_writes. Both initial confirm and replay must report 0 writes.
    reordered = {
        **doc,
        "draft": graph({**obj, "tags": ["beta", "alpha"]}).model_dump(mode="json"),
    }
    noop_preview = preview(client, space, json.dumps(reordered, ensure_ascii=False).encode())
    assert noop_preview["proposal_summary"]["update"] == 1
    initial = confirm(
        client, space, noop_preview, idempotency_key="fiction-noop-replay-01"
    )
    assert initial.status_code == 200, initial.text
    assert initial.json()["written_count"] == 0
    assert initial.json()["issues"] == []
    replay = confirm(
        client, space, noop_preview, idempotency_key="fiction-noop-replay-01"
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == initial.json()

    # Adding an unrelated unbound dataset manually later must not leak into the
    # confirmed import's replay issues or GET report issues.
    ossie_preview = preview(
        client, space, json.dumps(count_document()).encode(), "ossie-0.2", prepare=False
    )
    ossie_confirmed = confirm(
        client, space, ossie_preview, idempotency_key="fiction-scope-replay-01"
    ).json()
    sid = ossie_confirmed["session_id"]
    imported_dataset_ids = {
        i["target_id"] for i in ossie_confirmed["issues"] if i["code"] == "CONNECTION_UNBOUND"
    }
    assert len(imported_dataset_ids) == 1

    current = session(client, space, sid)
    extra_ds_id = str(uuid4())
    extra_ds = {
        "id": extra_ds_id,
        "display_name": "手工新增数据集",
        "name": "manual_extra_table",
        "description": "",
        "source_kind": "table",
        "connection_id": None,
        "schema_name": "public",
        "table_name": "manual_extra_table",
        "dialect": "postgres",
        "columns": None,
        "snapshot_date_column": None,
    }
    save_resp = client.post(
        f"/api/v1/workspaces/{space}/sessions/{sid}/element-saves",
        json={
            "target_kind": "dataset",
            "target_id": extra_ds_id,
            "expected_session_revision": current["revision"],
            "draft": {
                **current["draft"],
                "datasets": [*current["draft"]["datasets"], extra_ds],
            },
        },
    )
    assert save_resp.status_code == 200, save_resp.text

    ossie_replay = confirm(
        client, space, ossie_preview, idempotency_key="fiction-scope-replay-01"
    ).json()
    assert ossie_replay == ossie_confirmed
    assert all(i["target_id"] != extra_ds_id for i in ossie_replay["issues"])
    reopened = client.get(
        import_root(space, ossie_preview["adapter"]) + "/" + ossie_preview["import_id"]
    ).json()
    assert reopened["confirmed"] == ossie_confirmed


def test_import_report_exposes_per_element_source_provenance(client, space):
    from ontofoundry_api.domain.evidence import check_material_evidence
    from ontofoundry_api.services.materials_lookup import material_lookup

    multi = document(
        entity("fiction_order"),
        entity("fiction_customer"),
        ontology_mappings=[ontology_map([dataset("orders")], name="fiction_scope")],
    )
    raw = json.dumps(multi, ensure_ascii=False).encode()
    p = preview(client, space, raw, "ossie-0.2", prepare=False)
    result = confirm(client, space, p).json()
    current = session(client, space, result["session_id"])
    reopened = client.get(
        import_root(space, p["adapter"]) + "/" + p["import_id"]
    ).json()
    sources = reopened["element_sources"]
    assert sources == p["element_sources"]
    obj_ids = {o["id"] for o in current["draft"]["object_types"]}
    ds_ids = {d["id"] for d in current["draft"]["datasets"]}
    assert obj_ids <= set(sources)
    assert ds_ids <= set(sources)
    with client.app.state.session_factory() as db:
        lookup = material_lookup(db, client.app.state.settings, space)
        for target_id in obj_ids | ds_ids:
            entry = sources[target_id]
            assert entry["material_id"] == p["material_id"]
            assert entry["material_sha256"] == p["formatted_sha256"]
            assert entry["filename"] == p["filename"]
            assert entry["source_path"]
            assert entry["locator"]["line_start"] >= 1
            assert entry["locator"]["line_end"] >= entry["locator"]["line_start"]
            assert entry["quote"]
            check_material_evidence(
                {
                    "kind": "material",
                    "id": str(uuid4()),
                    "material_id": entry["material_id"],
                    "material_sha256": entry["material_sha256"],
                    "locator": entry["locator"],
                    "quote": entry["quote"],
                },
                lookup,
                "导入出处",
            )


def test_confirm_write_failure_rolls_back_session_and_allows_same_request_retry(
    client, space
):
    from dataset_binding import _connection, _register
    from test_core1_import_matching import graph, object_type

    with client.app.state.session_factory() as db:
        connection = _connection(db, space, "postgresql")
        _register(
            db,
            connection,
            "public",
            "fiction_orders",
            [{"name": "order_code", "physical_type": "VARCHAR", "comment": ""}],
        )
        conn_name = connection.name
        db.commit()

    obj = object_type("fiction_order")
    code_prop = {
        "id": str(uuid4()),
        "owner_type_id": obj["id"],
        "display_name": "订单编号",
        "name": "order_code",
        "value_kind": "string",
    }
    note_prop = {
        "id": str(uuid4()),
        "owner_type_id": obj["id"],
        "display_name": "附加备注",
        "name": "extra_note",
        "value_kind": "string",
    }
    ds_id = str(uuid4())
    ds = {
        "id": ds_id,
        "display_name": "虚构订单表",
        "name": "fiction_orders",
        "description": "",
        "source_kind": "table",
        "connection_id": None,
        "schema_name": "public",
        "table_name": "fiction_orders",
        "dialect": "postgres",
        "columns": None,
        "snapshot_date_column": None,
    }
    mapping = {
        "id": str(uuid4()),
        "type_id": obj["id"],
        "binding_mode": "independent",
        "sources": [
            {
                "id": "main",
                "dataset_id": ds_id,
                "key_columns": ["order_code"],
            }
        ],
        "fields": {
            "order_code": {"kind": "column", "source_id": "main", "column": "order_code"},
            "extra_note": {"kind": "column", "source_id": "main", "column": "extra_col"},
        },
        "inherited_link_bindings": {},
    }
    draft = graph(obj).model_dump(mode="json")
    draft["properties"] = [code_prop, note_prop]
    draft["datasets"] = [ds]
    draft["mappings"] = [mapping]
    doc = {
        "format": "ontofoundry",
        "schema_version": "core-1",
        "exported_at": "2026-10-18T00:00:00Z",
        "connection_names": {ds_id: conn_name},
        "draft": draft,
    }

    p = preview(client, space, json.dumps(doc, ensure_ascii=False).encode(), prepare=False)
    assert not p["document_error"]
    assert not p["proposal_summary"]["blocked"]

    retry_key = "fiction-rollback-retry-01"
    failed = confirm(client, space, p, idempotency_key=retry_key)
    assert failed.status_code == 422, failed.text
    assert failed.json()["error"]["code"] == "JOIN_COLUMN_NOT_FOUND"

    with client.app.state.session_factory() as db:
        assert (
            list(
                db.scalars(
                    select(ModelingSessionRecord).where(
                        ModelingSessionRecord.workspace_id == space
                    )
                )
            )
            == []
        )
        assert (
            list(
                db.scalars(
                    select(ChangeEventRecord).where(
                        ChangeEventRecord.workspace_id == space
                    )
                )
            )
            == []
        )
        record = db.get(ImportRecord, p["import_id"])
        assert record.session_id is None
        assert record.confirmation_sha256 is None

    # Fix the synced table metadata so the missing column now exists, then retry
    # with the exact same confirmation request and idempotency key.
    with client.app.state.session_factory() as db:
        connection = _connection(db, space, "postgresql")
        _register(
            db,
            connection,
            "public",
            "fiction_orders",
            [
                {"name": "order_code", "physical_type": "VARCHAR", "comment": ""},
                {"name": "extra_col", "physical_type": "VARCHAR", "comment": ""},
            ],
        )
        db.commit()

    retried = confirm(client, space, p, idempotency_key=retry_key)
    assert retried.status_code == 200, retried.text
    result = retried.json()
    assert result["written_count"] == p["proposal_summary"]["create"]
    assert result["issues"] == []
    assert confirm(client, space, p, idempotency_key=retry_key).json() == result
    created = session(client, space, result["session_id"])
    assert len(created["draft"]["object_types"]) == 1
    assert len(created["draft"]["mappings"]) == 1

