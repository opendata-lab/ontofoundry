"""Check applicable declared source columns separately from final graph validity."""

from ontofoundry_api.domain.core import CoreDraft
from ontofoundry_api.domain.validation import validate_core_graph
from ontofoundry_api.services.errors import ServiceError


def validate_source_columns(draft):
    """Only known source/column pairs can be checked in an incomplete draft.

    Missing references and member/name constraints belong in validation reports;
    metadata not collected yet is not evidence of a missing physical column.
    No business connection or SQL is opened by this check.
    """
    datasets = {d["id"]: d for d in draft["datasets"]}
    objects = {o["id"]: o for o in draft["object_types"]}
    mappings = {m["type_id"]: m for m in draft["mappings"]}

    def columns(dataset_id, names, *, target_id: str, field_path: str):
        dataset = datasets.get(dataset_id)
        if dataset is None or not dataset.get("columns"):
            return
        known = {c["name"] for c in dataset["columns"]}
        missing = [name for name in names if name not in known]
        if missing:
            raise ServiceError(
                f"声明的来源列不存在：{', '.join(missing)}",
                code="JOIN_COLUMN_NOT_FOUND",
                status_code=422,
                details={
                    "target_id": target_id,
                    "dataset_id": str(dataset_id),
                    "field_path": field_path,
                },
            )

    def join(value, *, target_id: str, field_path: str):
        if value and value["kind"] == "mapping_table":
            columns(
                value["dataset_id"],
                value["source_columns"],
                target_id=target_id,
                field_path=f"{field_path}/source_columns",
            )
            columns(
                value["dataset_id"],
                value["target_columns"],
                target_id=target_id,
                field_path=f"{field_path}/target_columns",
            )

    for dataset in datasets.values():
        if dataset.get("snapshot_date_column"):
            columns(
                dataset["id"],
                [dataset["snapshot_date_column"]],
                target_id=str(dataset["id"]),
                field_path="snapshot_date_column",
            )
    for mapping in draft["mappings"]:
        mapping_id = str(mapping["id"])
        sources, visited, current = {}, set(), mapping["type_id"]
        chain = []
        while current in objects and current not in visited:
            visited.add(current)
            if current in mappings:
                chain.append(mappings[current])
            current = objects[current].get("extends")
        for ancestor in reversed(chain):
            if ancestor["binding_mode"] == "independent":
                sources = {}
            sources.update({s["id"]: s for s in ancestor["sources"]})
        for src_idx, source in enumerate(mapping["sources"]):
            columns(
                source["dataset_id"],
                source["key_columns"],
                target_id=mapping_id,
                field_path=f"sources/{src_idx}/key_columns",
            )
        for prop_name, field in mapping["fields"].items():
            if field["kind"] == "column" and field["source_id"] in sources:
                columns(
                    sources[field["source_id"]]["dataset_id"],
                    [field["column"]],
                    target_id=mapping_id,
                    field_path=f"fields/{prop_name}/column",
                )
        for link_id, value in mapping.get("inherited_link_bindings", {}).items():
            join(
                value,
                target_id=mapping_id,
                field_path=f"inherited_link_bindings/{link_id}",
            )
    for link in draft["link_types"]:
        join(link.get("data_join"), target_id=str(link["id"]), field_path="data_join")


def datasets_to_check(before, after):
    """Datasets new or changed since `before`."""
    old = {d["id"]: d for d in before.get("datasets", [])}
    return [
        (index, dataset)
        for index, dataset in enumerate(CoreDraft.model_validate(after).datasets)
        if old.get(str(dataset.id)) != dataset.model_dump(mode="json")
    ]


def dataset_checks(db, workspace_id, before, after, settings):
    """Read-only source checks shown before publishing; nothing is raised."""
    from ontofoundry_api.services.dataset_validation import check_dataset

    result = []
    for _, dataset in datasets_to_check(before, after):
        checked = check_dataset(db, workspace_id, dataset, settings)
        result.append(
            {
                "dataset_id": str(dataset.id),
                "name": dataset.name,
                "display_name": dataset.display_name,
                "valid": checked["valid"],
                "diagnostics": checked["diagnostics"],
            }
        )
    return result


def validate_join_columns(db, workspace_id, before, after, settings, *, probe=True, allow_unbound=False):
    """Check changed datasets' sources. ``allow_unbound`` lets a proposal carry
    a dataset whose connection the reviewer has yet to choose; accepting it
    still requires one."""
    from ontofoundry_api.services.dataset_validation import enforce_dataset

    for index, dataset in datasets_to_check(before, after):
        if allow_unbound and not dataset.connection_id:
            continue
        checked = enforce_dataset(db, workspace_id, dataset, settings, probe=probe)
        after["datasets"][index] = checked.model_dump(mode="json")

    validate_source_columns(after)
    try:
        validate_core_graph(CoreDraft.model_validate(after))
    except ValueError as exc:
        raise ServiceError(
            "定义引用校验失败：" + str(exc), code="VALIDATION_FAILED", status_code=422
        ) from exc
