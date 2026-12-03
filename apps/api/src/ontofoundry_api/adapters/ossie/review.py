"""Resolve source locators from Ossie import reports against the live draft."""

from __future__ import annotations

import json
from uuid import UUID

from sqlglot import exp
from sqlglot.errors import SqlglotError

from ontofoundry_api.adapters.ossie.mappings import parse_expression
from ontofoundry_api.domain.bindings import resolve_binding
from ontofoundry_api.domain.core import (
    ColumnBinding,
    CoreDraft,
    Dataset,
    DirectJoin,
    PropertiesKey,
)
from ontofoundry_api.domain.graph import draft_index

_IMPORT_GAPS = {"PhysicalRelationship", "RelationshipBinding"}


def _original(issue: dict) -> dict:
    return json.loads(issue["original"]) if issue.get("original") else {}


def _physical_columns(raw: dict, dataset: Dataset, names: list[str]) -> list[str] | None:
    fields = {
        field.get("name"): field.get("expression")
        for field in raw.get("fields", [])
        if isinstance(field, dict) and isinstance(field.get("name"), str)
    }
    columns = []
    for name in names:
        try:
            expression = parse_expression(fields.get(name), dataset.dialect)
        except (ValueError, SqlglotError):
            return None
        if (
            not isinstance(expression, exp.Column)
            or expression.db
            or expression.table not in ("", raw["name"], dataset.table_name)
        ):
            return None
        columns.append(expression.name)
    return columns


def _relation_key(source, left_columns, target, right_columns):
    if not left_columns or not right_columns:
        return None
    width = len(left_columns)
    if (
        width != len(right_columns)
        or width != len(set(left_columns))
        or width != len(set(right_columns))
    ):
        return None
    return source, target, frozenset(zip(left_columns, right_columns, strict=True))


def _bound_relations(draft: CoreDraft) -> set:
    """Index existing physical column pairs without inferring keys from table names."""
    index = draft_index(draft)

    def property_columns(binding, ids):
        entries = [binding.fields.get(index.properties[prop].name) for prop in ids]
        if not entries or not all(isinstance(entry, ColumnBinding) for entry in entries):
            return None, []
        sources = {entry.source_id for entry in entries}
        if (
            len(sources) != 1
            or (source := binding.sources.get(entries[0].source_id)) is None
        ):
            return None, []
        return source.dataset_id, [entry.column for entry in entries]

    def end_key(binding, key):
        if isinstance(key, PropertiesKey):
            return property_columns(binding, key.property_ids)
        return (
            (binding.main.dataset_id, binding.main.key_columns)
            if binding.main
            else (None, [])
        )

    def link_keys(link, join, source_type_id):
        left = resolve_binding(draft, source_type_id)
        right = resolve_binding(draft, link.target_type_id)
        if isinstance(join, DirectJoin):
            source, left_columns = property_columns(left, join.source_property_ids)
            target, right_columns = property_columns(right, join.target_property_ids)
            yield _relation_key(source, left_columns, target, right_columns)
        else:
            source, left_columns = end_key(left, join.source_key)
            target, right_columns = end_key(right, join.target_key)
            yield _relation_key(join.dataset_id, join.source_columns, source, left_columns)
            yield _relation_key(join.dataset_id, join.target_columns, target, right_columns)

    keys = set()
    for link in draft.link_types:
        if link.data_join is not None:
            keys.update(link_keys(link, link.data_join, link.source_type_id))
    for mapping in draft.mappings:
        binding = resolve_binding(draft, mapping.type_id)
        if binding.main:
            for source in binding.sources.values():
                if source.id != binding.main.id:
                    keys.add(
                        _relation_key(
                            binding.main.dataset_id,
                            binding.main.key_columns,
                            source.dataset_id,
                            source.key_columns,
                        )
                    )
        for link_id, join in mapping.inherited_link_bindings.items():
            keys.update(link_keys(index.links[link_id], join, mapping.type_id))
    keys.discard(None)
    return keys


def review_gaps(report: dict, converted: dict, preview: dict, draft: CoreDraft):
    # Older and current reports keep dropped declarations and their converted
    # endpoints separately. Resolve from the stored source identities so a
    # rename in the current draft does not lose an outstanding gap.
    issues = report.get("issues", [])
    gaps = [
        issue
        for issue in issues
        if issue["construct"] in _IMPORT_GAPS
        and issue["outcome"] == "dropped"
        and issue["completion_status"] == "available"
    ]
    if not gaps:
        return
    bound_relations = _bound_relations(draft)
    original = draft_index(CoreDraft.model_validate(converted))
    current = draft_index(draft)
    id_map = preview.get("id_map", {})
    blocked = {entry["target_id"] for entry in preview.get("blocked", [])}
    sources = {}
    dataset_sources = {}
    link_names = {}
    concept_ids = {}
    for issue in issues:
        path = issue["source_path"]
        category = issue["construct"]
        targets = issue.get("target_element_ids", [])
        if (
            path.startswith("/ontology_mappings/")
            and "/concept_mappings/" in path
            and len(path.split("/")) == 5
        ):
            sources[path] = issue
        if issue["outcome"] != "converted" or not targets:
            continue
        if category == "datasets" and "/semantic_model/datasets/" in path:
            raw = _original(issue)
            dataset_sources[path.split("/semantic_model/")[0], raw["name"]] = (
                targets[0],
                raw,
            )
        elif (
            category == "object_types"
            and path.startswith("/ontology/")
            and len(path.split("/")) == 3
        ):
            concept = _original(issue).get("concept")
            if concept:
                concept_ids[concept] = UUID(targets[0])
        elif category == "link_types":
            name = _original(issue).get("name")
            if name:
                link_names[UUID(targets[0])] = name
    concepts = {identity: name for name, identity in concept_ids.items()}

    def mapped_id(identity):
        return UUID(id_map.get(str(identity), str(identity)))

    def live(identity):
        return identity in current.elements and str(identity) not in blocked

    for issue in gaps:
        path = issue["source_path"]
        raw = _original(issue)
        basis = {
            "source_path": path,
            "source_locator": issue["source_locator"],
            "declaration": raw,
        }
        if issue["construct"] == "PhysicalRelationship":
            scope = path.split("/semantic_model/")[0]
            known = []
            for side in ("from", "to"):
                endpoint = dataset_sources.get((scope, raw.get(side)))
                if endpoint:
                    identity, dataset = endpoint
                    columns = _physical_columns(
                        dataset,
                        original.datasets[UUID(identity)],
                        raw.get(side + "_columns", []),
                    )
                    known.append((side, mapped_id(identity), columns))
            if not known or any(not live(identity) for _, identity, _ in known):
                continue
            if len(known) == 2:
                (_, source, left), (_, target, right) = known
                if _relation_key(source, left, target, right) in bound_relations:
                    continue
            yield {
                "kind": "physical_relationship",
                "target_kind": "dataset",
                "target_id": known[0][1],
                "message": issue["message"],
                "basis": {
                    **basis,
                    "datasets": {
                        side: {"id": identity, "physical_columns": columns}
                        for side, identity, columns in known
                    },
                },
            }
        else:
            parent = sources.get(path.split("/link_mappings/")[0], {})
            owner = concept_ids.get(_original(parent).get("concept"))
            relationship = raw.get("relationship")
            if owner is None or not relationship:
                continue
            lineage = original.lineage(owner)
            prefix, dot, rest = relationship.partition(".")
            if dot and prefix in {concepts.get(identity) for identity in lineage}:
                relationship = rest
            link = next(
                (
                    link
                    for ancestor in lineage
                    for _, link in original.outgoing_by_owner.get(ancestor, [])
                    if link_names.get(link.id, link.name) == relationship
                ),
                None,
            )
            if link is None or not live(mapped_id(link.id)):
                continue
            target_id = mapped_id(link.id)
            if current.links[target_id].data_join is not None:
                continue
            current_owner = mapped_id(owner)
            if current_owner not in current.objects:
                continue
            if target_id in resolve_binding(draft, current_owner).link_bindings:
                continue
            yield {
                "kind": "relationship_binding",
                "target_kind": "link_type",
                "target_id": target_id,
                "message": issue["message"],
                "basis": basis,
            }
