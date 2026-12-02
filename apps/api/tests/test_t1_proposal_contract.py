"""Whole-batch core proposal parsing, evidence, stable IDs and pinned context."""

import json
from uuid import uuid4

import pytest

from ontofoundry_api.contracts.proposals import (
    ProposalContractError,
    RunContext,
    parse_result,
    result_schema,
)
from ontofoundry_api.domain.canonical import snapshot_sha256
from ontofoundry_api.domain.snapshot import empty_snapshot
from ontofoundry_api.services.demo import build_demo_draft


def context(draft=None):
    draft = draft or build_demo_draft().model_dump(mode="json")
    return RunContext(
        draft["workspace_id"],
        str(uuid4()),
        "round",
        None,
        snapshot_sha256(draft),
        1,
        snapshot_sha256(draft),
        draft,
    )


def result(ctx, items):
    return {"items": items_only(items)}


# SC-08: a result carries only items; before and target hashes are the
# platform's. Fixtures may still describe them, so drop them here.
PLATFORM_FIELDS = ("before", "expected_target_hash")


def items_only(items):
    return [{k: v for k, v in item.items() if k not in PLATFORM_FIELDS} for item in items]


def create(ref, kind, after):
    return {
        "operation": "create",
        "target_kind": kind,
        "client_ref": ref,
        "before": None,
        "after": after,
    }


def parse(payload, ctx, lookup=lambda _: None):
    return parse_result(json.dumps(payload).encode(), ctx, lookup)


def test_schema_has_exact_eleven_targets():
    assert set(result_schema()["$defs"]["item"]["properties"]["target_kind"]["enum"]) == {
        "object_type",
        "property",
        "link_type",
        "rule",
        "metric",
        "dataset",
        "mapping",
        "material_object",
        "material_link",
        "value_type",
        "action",
    }


def test_nested_column_and_ratio_client_refs():
    ctx = context(empty_snapshot(uuid4()))
    items = [
        create(
            "ds",
            "dataset",
            {
                "name": "daily",
                "table_name": "fictional_daily",
                "columns": [{"name": "n", "physical_type": "integer"}],
            },
        ),
        create(
            "n",
            "metric",
            {
                "kind": "simple",
                "display_name": "数量",
                "name": "quantity",
                "dataset_id": {"client_ref": "ds"},
                "aggregation": "sum",
                "measure": {"dataset_id": {"client_ref": "ds"}, "column": "n"},
            },
        ),
        create(
            "r",
            "metric",
            {
                "kind": "ratio",
                "display_name": "占比",
                "name": "share",
                "numerator_id": {"client_ref": "n"},
                "denominator_id": {"client_ref": "n"},
            },
        ),
    ]
    payload = result(ctx, items)
    parsed = parse(payload, ctx)
    assert parsed == parse(payload, ctx)
    assert parsed.items[1].after["dataset_id"] == parsed.items[0].target_id
    assert parsed.items[2].after["numerator_id"] == parsed.items[1].target_id


@pytest.mark.parametrize(
    "mutation", ["duplicate", "unknown", "old_kind", "context"]
)
def test_whole_result_rejected(mutation):
    ctx = context()
    payload = result(
        ctx, [create("new", "object_type", {"display_name": "新增", "name": "fresh"})]
    )
    if mutation == "duplicate":
        payload["items"] *= 2
    if mutation == "unknown":
        payload["items"][0]["after"]["extends"] = {"client_ref": "missing"}
    if mutation == "old_kind":
        payload["items"][0]["target_kind"] = "entity_type"
    if mutation == "context":
        payload["run_token"] = "other"
    with pytest.raises(ProposalContractError):
        parse(payload, ctx)


def test_material_quote_checked_and_manual_cannot_be_authored():
    ctx = context()
    eid = str(uuid4())
    evidence = {
        "kind": "material",
        "id": eid,
        "material_id": "fictional-material",
        "material_sha256": "a" * 64,
        "locator": {"line_start": 1, "line_end": 1},
        "quote": "客户",
    }
    item = create(
        "new",
        "object_type",
        {"display_name": "新增", "name": "fresh", "evidence": [evidence]},
    )
    assert parse(result(ctx, [item]), ctx, lambda _: ("a" * 64, ["客户订单"])).items
    evidence["quote"] = "不存在"
    with pytest.raises(ProposalContractError):
        parse(result(ctx, [item]), ctx, lambda _: ("a" * 64, ["客户订单"]))


def test_platform_quotes_the_cited_lines_when_no_quote_is_written():
    ctx = context()
    evidence = {"kind": "material", "material_id": "fictional-material", "locator": {"line_start": 2, "line_end": 3}}
    item = create("new", "object_type", {"display_name": "新增", "name": "fresh", "evidence": [evidence]})
    lines = ["标题", "  客户下单 ", "后由仓库发货", "其他"]

    def quoted():
        parsed = parse(result(ctx, [item]), ctx, lambda _: ("a" * 64, lines))
        return parsed.items[0].after["evidence"][0]

    first = quoted()
    assert first["quote"] == "客户下单 后由仓库发货" and first["material_sha256"] == "a" * 64
    assert quoted()["id"] == first["id"]  # filled before the id is derived: stable




def mapping_name_collision_items():
    names = [
        "source_id",
        "target_id",
        "type_id",
        "property_id",
        "dataset_id",
        "source_property_ids",
        "inherited_link_bindings",
        "values",
        "evidence",
        "kind",
    ]
    return [
        create(
            "collision-type",
            "object_type",
            {"display_name": "星港客户", "name": "starport_customer"},
        ),
        *[
            create(
                "prop-" + name,
                "property",
                {
                    "owner_type_id": {"client_ref": "collision-type"},
                    "display_name": "属性" + name,
                    "name": name,
                    "value_kind": "string",
                },
            )
            for name in names
        ],
        create(
            "collision-dataset",
            "dataset",
            {
                "name": "fictional_collision",
                "table_name": "fictional_collision",
                "columns": [{"name": name, "physical_type": "text"} for name in names],
            },
        ),
        create(
            "collision-mapping",
            "mapping",
            {
                "type_id": {"client_ref": "collision-type"},
                "binding_mode": "independent",
                "sources": [
                    {
                        "id": "main",
                        "dataset_id": {"client_ref": "collision-dataset"},
                        "key_columns": ["source_id"],
                    }
                ],
                "fields": {
                    name: {"kind": "column", "source_id": "main", "column": name}
                    for name in names
                },
            },
        ),
    ]


def test_mapping_names_are_not_reference_paths():
    from ontofoundry_api.contracts.proposals import apply_items
    from ontofoundry_api.domain.core import CoreDraft
    from ontofoundry_api.domain.validation import validate_core_graph

    ctx = context(empty_snapshot(uuid4()))
    items = mapping_name_collision_items()
    parsed = parse(result(ctx, items), ctx)
    assert parsed.items[-1].after["fields"] == items[-1]["after"]["fields"]
    candidate = validate_core_graph(
        CoreDraft.model_validate(apply_items(ctx.draft, parsed.items))
    )
    assert candidate.mappings[0].sources[0].dataset_id == candidate.datasets[0].id


@pytest.mark.parametrize(
    "name,reading",
    [
        ("汇报给", "{source}汇报给{target}"),
        ("reports_to", "员工汇报给主管"),
        ("reports_to", "{source}汇报给{other}{target}"),
        ("reports_to", "{{source}}汇报给{target}"),
        ("reports_to", "{source}汇报给{target}{"),
    ],
)
def test_schema_rejects_invalid_relationship_names_and_readings(name, reading):
    from jsonschema import Draft202012Validator

    ctx = context()
    identity = ctx.draft["object_types"][0]["id"]
    payload = result(
        ctx,
        [
            create(
                "reports",
                "link_type",
                {
                    "name": name,
                    "source_type_id": identity,
                    "target_type_id": identity,
                    "multiplicity": "many_to_one",
                    "verbalizes": [reading],
                },
            )
        ],
    )
    assert list(Draft202012Validator(result_schema()).iter_errors(payload))
    with pytest.raises(ProposalContractError) as error:
        parse(payload, ctx)
    assert error.value.code == "RESULT_SCHEMA_INVALID"


def test_committed_proposal_schema_matches_runtime():
    from pathlib import Path

    import ontofoundry_api.contracts.proposals as contract

    schema = json.loads(
        Path(contract.__file__)
        .with_name("ontofoundry.proposals.v1.schema.json")
        .read_text()
    )
    assert schema == result_schema()


def test_same_batch_definitions_instances_and_link_resolve_instance_ids():
    import hashlib

    material_text = "澄页图书馆记录：借阅记录 L-101 对应索赔记录 C-201。\n"
    material_sha = hashlib.sha256(material_text.encode()).hexdigest()
    material_id = str(uuid4())
    evidence = [
        {
            "kind": "material",
            "material_id": material_id,
            "locator": {"line_start": 1, "line_end": 1},
            "quote": "借阅记录 L-101 对应索赔记录 C-201",
        }
    ]
    items = [
        create(
            "loan_type",
            "object_type",
            {"name": "fictional_loan", "display_name": "借阅记录", "evidence": evidence},
        ),
        create(
            "loan_code",
            "property",
            {
                "owner_type_id": {"client_ref": "loan_type"},
                "name": "loan_no",
                "display_name": "借阅号",
                "value_kind": "string",
                "required": True,
                "unique": True,
                "evidence": evidence,
            },
        ),
        create(
            "claim_type",
            "object_type",
            {"name": "fictional_claim", "display_name": "索赔记录", "evidence": evidence},
        ),
        create(
            "claim_code",
            "property",
            {
                "owner_type_id": {"client_ref": "claim_type"},
                "name": "claim_no",
                "display_name": "索赔号",
                "value_kind": "string",
                "required": True,
                "unique": True,
                "evidence": evidence,
            },
        ),
        create(
            "claim_for_loan",
            "link_type",
            {
                "name": "claim_for_loan",
                "display_name": "对应借阅",
                "source_type_id": {"client_ref": "claim_type"},
                "target_type_id": {"client_ref": "loan_type"},
                "multiplicity": "many_to_one",
                "evidence": evidence,
            },
        ),
        create(
            "loan_inst",
            "material_object",
            {
                "type_id": {"client_ref": "loan_type"},
                "values": {"loan_no": "L-101"},
                "evidence": evidence,
            },
        ),
        create(
            "claim_inst",
            "material_object",
            {
                "type_id": {"client_ref": "claim_type"},
                "values": {"claim_no": "C-201"},
                "evidence": evidence,
            },
        ),
        create(
            "claim_link",
            "material_link",
            {
                "type_id": {"client_ref": "claim_for_loan"},
                "source_id": {"client_ref": "claim_inst"},
                "target_id": {"client_ref": "loan_inst"},
                "evidence": evidence,
            },
        ),
    ]
    ctx = context(empty_snapshot(uuid4()))
    parsed = parse(
        result(ctx, items),
        ctx,
        lambda mid: (material_sha, material_text.splitlines()) if mid == material_id else None,
    )
    loan, claim, link = parsed.items[-3:]
    assert (link.after["source_id"], link.after["target_id"]) == (
        claim.target_id,
        loan.target_id,
    )


def test_import_id_rewrite_preserves_reference_named_mapping_fields():
    from ontofoundry_api.contracts.proposals import apply_items
    from ontofoundry_api.domain.core import CoreDraft
    from ontofoundry_api.services.import_matching import rewrite_import_ids

    ctx = context(empty_snapshot(uuid4()))
    parsed = parse(result(ctx, mapping_name_collision_items()), ctx)
    draft = CoreDraft.model_validate(apply_items(ctx.draft, parsed.items))
    ids = {item.target_id: str(uuid4()) for item in parsed.items}
    rewritten = rewrite_import_ids(draft, ids)
    assert rewritten.mappings[0].fields == draft.mappings[0].fields
    assert str(rewritten.mappings[0].type_id) == ids[str(draft.mappings[0].type_id)]
    assert (
        str(rewritten.mappings[0].sources[0].dataset_id) == ids[str(draft.datasets[0].id)]
    )


def test_platform_fills_the_material_hash_of_evidence():
    # SC-08: evidence names a material by id; the hash comes from the platform.
    ctx = context()
    lines = ["虚构书架登记"]
    lookup = lambda mid: ("a" * 64, lines) if mid == "fictional-material" else None  # noqa: E731
    evidence = {"kind": "material", "material_id": "fictional-material",
                "locator": {"line_start": 1, "line_end": 1}, "quote": "书架"}
    item = create("shelf", "object_type", {"name": "fictional_shelf", "evidence": [evidence]})
    parsed = parse(result(ctx, [item]), ctx, lookup)
    assert parsed.items[0].after["evidence"][0]["material_sha256"] == "a" * 64
    # A stated hash that does not match is still refused.
    item["after"]["evidence"][0]["material_sha256"] = "b" * 64
    with pytest.raises(ProposalContractError, match="哈希"):
        parse(result(ctx, [item]), ctx, lookup)
