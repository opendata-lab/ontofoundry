"""Version-scoped ontology retrieval, projections and shared REST/MCP pagination."""

import json
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from ontofoundry_api.contracts.read_models import OntologySearchRead, OntologySearchRequest
from ontofoundry_api.domain.bindings import resolve_binding
from ontofoundry_api.domain.core import CoreDraft, MaterialLink, MaterialObject
from ontofoundry_api.domain.graph import draft_index
from ontofoundry_api.domain.instance_display import document_display_text
from ontofoundry_api.domain.models import COLLECTIONS, ElementKind
from ontofoundry_api.domain.snapshot import empty_snapshot
from ontofoundry_api.services.access import (
    authorization_fingerprint,
    can_read_mappings,
)
from ontofoundry_api.services.cursors import decode_cursor, encode_cursor
from ontofoundry_api.services.errors import ServiceError
from ontofoundry_api.services.metric_query import dataset_for
from ontofoundry_api.services.ontology_query import (
    current_version,
    read_context,
    snapshot_of,
)
from ontofoundry_api.services.workspaces import get_workspace

_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_ORDER = {
    "name_in_query": 0,
    "query_in_name": 1,
    "vector": 2,
    "description": 3,
    "expansion": 4,
}


def normalize(text: str) -> str:
    return "".join(
        c
        for c in unicodedata.normalize("NFKC", text).translate(_ASCII_LOWER)
        if not c.isspace()
    )


def normalized_positions(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Map NFKC compositions and expansions back to complete original spans."""
    previous = ""
    positions: list[tuple[int, int]] = []
    for i in range(len(text)):
        normalized = unicodedata.normalize("NFKC", text[: i + 1])
        common = 0
        while (
            common < min(len(previous), len(normalized))
            and previous[common] == normalized[common]
        ):
            common += 1
        start = min((p[0] for p in positions[common:]), default=i)
        positions[common:] = [(start, i + 1)] * (len(normalized) - common)
        previous = normalized
    kept = [
        (c.translate(_ASCII_LOWER), p)
        for c, p in zip(previous, positions, strict=True)
        if not c.isspace()
    ]
    return "".join(c for c, _ in kept), [p for _, p in kept]


def remaining_fragments(query: str, spans: Sequence[tuple[int, int]]) -> list[str]:
    covered = [False] * len(query)
    for start, end in spans:
        covered[start:end] = [True] * (end - start)
    fragments, current = [], []
    for i, char in enumerate(query):
        if covered[i] or char.isspace() or unicodedata.category(char).startswith("P"):
            if current:
                fragments.append("".join(current))
                current = []
        else:
            current.append(char)
    if current:
        fragments.append("".join(current))
    return fragments


@dataclass(frozen=True)
class SearchElement:
    id: str
    kind: str
    definition: dict


@dataclass(frozen=True)
class RecallHit:
    id: str
    match: dict
    # All name occurrences count, even when a different alias wins the ranking.
    covered_spans: tuple[tuple[int, int], ...] = ()

    @property
    def sort_key(self):
        return (
            _ORDER[self.match["by"]],
            -len(normalize(self.match.get("text", ""))),
            self.id,
        )


class RecallSource(Protocol):
    name: Literal["keyword", "vector"]

    def recall(
        self, query: str, elements: Sequence[SearchElement]
    ) -> Sequence[RecallHit]: ...


def search_names(element: SearchElement) -> list[str]:
    d = element.definition
    identifier = d["name"]
    return list(
        dict.fromkeys(
            [
                *([d["display_name"]] if d.get("display_name") else []),
                identifier,
                *(
                    [" ".join(identifier.split("_")), *filter(None, identifier.split("_"))]
                    if "_" in identifier
                    else []
                ),
                *d.get("synonyms", []),
            ]
        )
    )


class KeywordRecall:
    name = "keyword"

    def recall(self, query: str, elements: Sequence[SearchElement]) -> Sequence[RecallHit]:
        q, positions = normalized_positions(query)
        hits: dict[str, RecallHit] = {}
        description_coverage = []
        for element in elements:
            candidates, spans = [], []
            for text in search_names(element):
                term = normalize(text)
                if not term:
                    continue
                if q and term in q:
                    candidates.append(
                        RecallHit(element.id, {"by": "name_in_query", "text": text})
                    )
                    start = q.find(term)
                    while start >= 0:
                        spans.append(
                            (positions[start][0], positions[start + len(term) - 1][1])
                        )
                        start = q.find(term, start + 1)
                elif q in term:
                    candidates.append(
                        RecallHit(element.id, {"by": "query_in_name", "text": query})
                    )
                    description_coverage.append((0, len(query)))
            if candidates:
                best = min(candidates, key=lambda h: h.sort_key)
                hits[element.id] = RecallHit(element.id, best.match, tuple(spans))
                description_coverage.extend(spans)
        fragments = remaining_fragments(query, description_coverage)
        for element in elements:
            if element.id in hits:
                continue
            description = normalize(element.definition.get("description", ""))
            matched = [
                fragment
                for fragment in fragments
                if len(normalize(fragment)) >= 2 and normalize(fragment) in description
            ]
            if matched:
                text = max(matched, key=lambda t: len(normalize(t)))
                hits[element.id] = RecallHit(
                    element.id, {"by": "description", "text": text}
                )
        return list(hits.values())


DEFAULT_SOURCES: tuple[RecallSource, ...] = (KeywordRecall(),)


# Searchable ontology kinds: mappings are internal physical bindings and never recalled.
SEARCHABLE_KINDS = (
    "object_type",
    "property",
    "link_type",
    "rule",
    "metric",
    "dataset",
    "value_type",
    "action",
)


def visible_elements(draft: CoreDraft, *, mappings: bool) -> list[SearchElement]:
    """Use an allowlist so recall sources never receive evidence or hidden columns."""
    elements = []
    for kind in SEARCHABLE_KINDS:
        values = (
            []
            if kind == "dataset" and not mappings
            else getattr(draft, COLLECTIONS[ElementKind(kind)])
        )
        for value in values:
            raw = value.model_dump(mode="json")
            allowed = {"id", "name", "display_name", "description", "synonyms"}
            if kind == "object_type":
                allowed |= {"title_property_id"}
            elif kind == "property":
                allowed |= {"owner_type_id", "value_kind", "value_type_id", "identifier"}
            elif kind == "link_type":
                allowed |= {
                    "source_type_id",
                    "target_type_id",
                    "source_role_name",
                    "target_role_name",
                    "multiplicity",
                }
            elif kind == "rule":
                allowed |= {"owner_id", "owner_kind"}
            elif kind == "metric":
                allowed |= {"kind", "aggregation", "numerator_id", "denominator_id"}
                if mappings:
                    allowed |= {"measure", "time_field", "filters", "expression"}
            elif kind == "action":
                allowed |= {"target_type_id"}
            elements.append(
                SearchElement(
                    str(value.id), kind, {k: v for k, v in raw.items() if k in allowed}
                )
            )
    return elements


def expansion_targets(element: SearchElement, draft: CoreDraft, *, mappings: bool):
    d = element.definition
    if element.kind == "metric":
        if mappings:
            metric = next(m for m in draft.metrics if str(m.id) == element.id)
            dataset = dataset_for(draft, metric)
            for obj in draft.object_types:
                binding = resolve_binding(draft, obj.id)
                if any(s.dataset_id == dataset.id for s in binding.sources.values()):
                    yield str(obj.id), "metric_dataset_bound_type"
        if d["kind"] == "ratio":
            yield d["numerator_id"], "metric_numerator"
            yield d["denominator_id"], "metric_denominator"
    elif element.kind == "object_type":
        if d.get("title_property_id"):
            yield d["title_property_id"], "object_title_property"
        for link in draft.link_types:
            if element.id in {str(link.source_type_id), str(link.target_type_id)}:
                yield str(link.id), "object_link_type"
        for action in draft_index(draft).effective_actions(UUID(element.id)):
            yield str(action.id), "object_action"
    elif element.kind == "property":
        yield d["owner_type_id"], "property_owner"
    elif element.kind == "link_type":
        yield d["source_type_id"], "link_source_type"
        yield d["target_type_id"], "link_target_type"
    elif element.kind == "action":
        if d.get("target_type_id"):
            yield d["target_type_id"], "action_target_type"


def item_summary(
    element: SearchElement,
    match: dict,
    lookup: dict[str, SearchElement],
    draft: CoreDraft,
    *,
    mappings: bool,
    query: str,
):
    d = element.definition
    item = {
        "id": element.id,
        "kind": element.kind,
        "display_name": d.get("display_name"),
        "name": d["name"],
        "summary": d.get("description", ""),
        "match": match,
        "matched_synonyms": [
            s
            for s in d.get("synonyms", [])
            if normalize(query) in normalize(s) or normalize(s) in normalize(query)
        ]
        if match["by"] != "expansion"
        else [],
    }

    def reference(identity):
        target = lookup[identity].definition
        return {
            "id": identity,
            "name": target["name"],
            "display_name": target.get("display_name"),
        }

    owner = d.get("owner_type_id", d.get("source_type_id", d.get("owner_id")))
    if owner:
        item.update(owner_id=owner, owner_kind=d.get("owner_kind", "object_type"))
    if element.kind == "object_type":
        item.update(
            synonyms=d.get("synonyms", []), title_property_id=d.get("title_property_id")
        )
    elif element.kind == "property":
        item.update(
            owner=reference(d["owner_type_id"]),
            value_kind=d["value_kind"],
            value_type_id=d.get("value_type_id"),
            identifier=d["identifier"],
            synonyms=d.get("synonyms", []),
        )
    elif element.kind == "link_type":
        item.update(
            {
                key: d.get(key)
                for key in (
                    "source_type_id",
                    "target_type_id",
                    "source_role_name",
                    "target_role_name",
                    "multiplicity",
                )
            }
        )
        item.update(
            source=reference(d["source_type_id"]), target=reference(d["target_type_id"])
        )
    elif element.kind == "metric":
        item["definition"] = {
            key: d[key]
            for key in (
                "kind",
                "aggregation",
                "measure",
                "time_field",
                "filters",
                "expression",
                "numerator_id",
                "denominator_id",
            )
            if key in d
        }
        if mappings:
            metric = next(m for m in draft.metrics if str(m.id) == element.id)
            dataset = dataset_for(draft, metric)
            item["dataset"] = {"id": str(dataset.id), "name": dataset.name}
    elif element.kind == "action":
        item["synonyms"] = d.get("synonyms", [])
        if d.get("target_type_id"):
            item["target_type_id"] = d["target_type_id"]
            item["target"] = reference(d["target_type_id"])
            item["owner_id"] = d["target_type_id"]
            item["owner_kind"] = "object_type"
    return item


def retrieve(
    query: str,
    draft: CoreDraft,
    *,
    mappings: bool,
    kinds=None,
    expand=True,
    sources: Sequence[RecallSource] = DEFAULT_SOURCES,
):
    index = getattr(draft, "_published_index", None)
    key = ("search-elements", mappings)
    if index is not None:
        if key not in index._memo:
            index._memo[key] = visible_elements(draft, mappings=mappings)
        elements = index._memo[key]
    else:
        elements = visible_elements(draft, mappings=mappings)
    lookup = {e.id: e for e in elements}
    hits: dict[str, RecallHit] = {}
    coverage = []
    retrieval = {"keyword": False, "vector": False}
    for source in sources:
        retrieval[source.name] = True
        for hit in source.recall(query, elements):
            if hit.id not in lookup:
                continue
            if hit.match["by"] == "name_in_query":
                coverage.extend(hit.covered_spans)
            if hit.id not in hits or hit.sort_key < hits[hit.id].sort_key:
                hits[hit.id] = hit
    direct = sorted(hits.values(), key=lambda h: h.sort_key)
    if expand:
        for hit in direct:
            for identity, relation in expansion_targets(
                lookup[hit.id], draft, mappings=mappings
            ):
                if identity in lookup and identity not in hits:
                    hits[identity] = RecallHit(
                        identity,
                        {"by": "expansion", "via": {"id": hit.id, "relation": relation}},
                    )
    ordered = sorted(hits.values(), key=lambda h: h.sort_key)
    items = [
        item_summary(lookup[h.id], h.match, lookup, draft, mappings=mappings, query=query)
        for h in ordered
        if not kinds or lookup[h.id].kind in kinds
    ]
    return items, retrieval, remaining_fragments(query, coverage)


def _mapping_search_elements(draft: CoreDraft) -> list[SearchElement]:
    """Build searchable elements for DataMapping definitions in content-only search."""
    index = draft_index(draft)
    elements: list[SearchElement] = []
    for mapping in draft.mappings:
        owner = index.objects.get(mapping.type_id)
        dataset_ids = [str(source.dataset_id) for source in mapping.sources]
        synonyms: list[str] = []
        if owner is not None:
            synonyms.extend(owner.synonyms)
        for source in mapping.sources:
            dataset = index.datasets.get(source.dataset_id)
            if dataset is not None:
                synonyms.append(dataset.name)
                if dataset.display_name:
                    synonyms.append(dataset.display_name)
                if dataset.table_name:
                    synonyms.append(dataset.table_name)
        for field_name, binding in mapping.fields.items():
            synonyms.append(field_name)
            if getattr(binding, "kind", None) == "column":
                synonyms.append(binding.column)
        owner_name = owner.name if owner is not None else str(mapping.type_id)
        owner_display = owner.display_name if owner is not None else None
        description = f"{mapping.binding_mode.value} " + (owner.description if owner is not None else "")
        elements.append(
            SearchElement(
                str(mapping.id),
                "mapping",
                {
                    "id": str(mapping.id),
                    "name": owner_name,
                    "display_name": owner_display,
                    "description": description.strip(),
                    "synonyms": list(dict.fromkeys(synonyms)),
                    "type_id": str(mapping.type_id),
                    "binding_mode": mapping.binding_mode.value,
                    "source_count": len(mapping.sources),
                    "field_count": len(mapping.fields),
                    "dataset_ids": dataset_ids,
                },
            )
        )
    return elements


def _instance_search_elements(
    draft: CoreDraft, instance_items: Sequence[dict]
) -> list[SearchElement]:
    """Build searchable elements for active/staged document instances and links."""
    index = draft_index(draft)
    objects_by_id: dict[str, tuple[MaterialObject, str, str]] = {}
    elements: list[SearchElement] = []
    for entry in instance_items:
        if entry.get("state") == "deleted":
            continue
        if entry.get("target_kind") != "material_object":
            continue
        obj = MaterialObject.model_validate(entry["element"])
        display_text = document_display_text(draft, obj)
        owner = index.objects.get(obj.type_id)
        state = entry.get("state", "active")
        objects_by_id[str(obj.id)] = (obj, display_text, state)
        synonyms = [str(v) for v in obj.values.values() if v is not None and str(v).strip()]
        if owner is not None:
            synonyms.append(owner.name)
            if owner.display_name:
                synonyms.append(owner.display_name)
        elements.append(
            SearchElement(
                str(obj.id),
                "material_object",
                {
                    "id": str(obj.id),
                    "name": display_text,
                    "display_name": display_text,
                    "description": " ".join(
                        f"{k}={v}" for k, v in obj.values.items() if v is not None
                    ),
                    "synonyms": list(dict.fromkeys(synonyms)),
                    "type_id": str(obj.type_id),
                    "values": dict(list(obj.values.items())[:4]),
                    "state": state,
                },
            )
        )
    for entry in instance_items:
        if entry.get("state") == "deleted":
            continue
        if entry.get("target_kind") != "material_link":
            continue
        link = MaterialLink.model_validate(entry["element"])
        link_type = index.links.get(link.type_id)
        source_entry = objects_by_id.get(str(link.source_id))
        target_entry = objects_by_id.get(str(link.target_id))
        source_text = source_entry[1] if source_entry is not None else str(link.source_id)
        target_text = target_entry[1] if target_entry is not None else str(link.target_id)
        link_name = link_type.name if link_type is not None else str(link.type_id)
        link_display = link_type.display_name if link_type is not None else None
        synonyms = [link_name, source_text, target_text]
        if link_display:
            synonyms.append(link_display)
        for endpoint in (source_entry, target_entry):
            if endpoint is not None:
                synonyms.extend(
                    str(v) for v in endpoint[0].values.values() if v is not None and str(v).strip()
                )
        elements.append(
            SearchElement(
                str(link.id),
                "material_link",
                {
                    "id": str(link.id),
                    "name": f"{source_text} -> {target_text}",
                    "display_name": link_display or link_name,
                    "description": link_type.description if link_type is not None else "",
                    "synonyms": list(dict.fromkeys(synonyms)),
                    "type_id": str(link.type_id),
                    "source_id": str(link.source_id),
                    "target_id": str(link.target_id),
                    "source_display_text": source_text,
                    "target_display_text": target_text,
                    "state": entry.get("state", "active"),
                },
            )
        )
    return elements


def _content_item_summary(
    element: SearchElement,
    match: dict,
    lookup: dict[str, SearchElement],
    draft: CoreDraft,
    *,
    mappings: bool,
    query: str,
) -> dict:
    if element.kind in SEARCHABLE_KINDS:
        return item_summary(element, match, lookup, draft, mappings=mappings, query=query)
    d = element.definition
    index = draft_index(draft)
    if element.kind == "mapping":
        owner = index.objects.get(UUID(d["type_id"]))
        return {
            "id": element.id,
            "kind": "mapping",
            "type_id": d["type_id"],
            "owner": {
                "id": d["type_id"],
                "name": owner.name if owner is not None else d["name"],
                "display_name": owner.display_name if owner is not None else d.get("display_name"),
            },
            "binding_mode": d["binding_mode"],
            "source_count": d["source_count"],
            "field_count": d["field_count"],
            "dataset_ids": d["dataset_ids"],
            "match": match,
        }
    if element.kind == "material_object":
        owner = index.objects.get(UUID(d["type_id"]))
        return {
            "id": element.id,
            "kind": "material_object",
            "type_id": d["type_id"],
            "type": (
                {"id": str(owner.id), "name": owner.name, "display_name": owner.display_name}
                if owner is not None
                else None
            ),
            "display_text": d["display_name"],
            "values": d["values"],
            "state": d["state"],
            "match": match,
        }
    link_type = index.links.get(UUID(d["type_id"]))
    return {
        "id": element.id,
        "kind": "material_link",
        "type_id": d["type_id"],
        "link_type": (
            {"id": str(link_type.id), "name": link_type.name, "display_name": link_type.display_name}
            if link_type is not None
            else None
        ),
        "source_id": d["source_id"],
        "target_id": d["target_id"],
        "source_display_text": d["source_display_text"],
        "target_display_text": d["target_display_text"],
        "state": d["state"],
        "match": match,
    }


def search_elements_in_content(
    query: str,
    draft: CoreDraft,
    *,
    instance_items: Sequence[dict] | None = None,
    mappings: bool = True,
    include_mapping_elements: bool = True,
    include_instances: bool = True,
    kinds: Sequence[str] | None = None,
    expand: bool = True,
    sources: Sequence[RecallSource] = DEFAULT_SOURCES,
):
    """Pure content-only search across definitions (optionally mappings) and instances (MM-14)."""
    elements = list(visible_elements(draft, mappings=mappings))
    if mappings and include_mapping_elements:
        elements.extend(_mapping_search_elements(draft))
    if include_instances and instance_items:
        elements.extend(_instance_search_elements(draft, instance_items))
    lookup = {e.id: e for e in elements}
    hits: dict[str, RecallHit] = {}
    coverage = []
    retrieval = {"keyword": False, "vector": False}
    for source in sources:
        retrieval[source.name] = True
        for hit in source.recall(query, elements):
            if hit.id not in lookup:
                continue
            if hit.match["by"] == "name_in_query":
                coverage.extend(hit.covered_spans)
            if hit.id not in hits or hit.sort_key < hits[hit.id].sort_key:
                hits[hit.id] = hit
    if not query.strip():
        # Ensure elements whose synthesized names are empty still appear in unfiltered listings.
        for element in elements:
            if element.id not in hits:
                hits[element.id] = RecallHit(element.id, {"by": "query_in_name", "text": ""})
    direct = sorted(hits.values(), key=lambda h: h.sort_key)
    if expand and query.strip():
        index = draft_index(draft)
        for hit in direct:
            elem = lookup[hit.id]
            if elem.kind in SEARCHABLE_KINDS:
                for identity, relation in expansion_targets(elem, draft, mappings=mappings):
                    if identity in lookup and identity not in hits:
                        hits[identity] = RecallHit(
                            identity,
                            {"by": "expansion", "via": {"id": hit.id, "relation": relation}},
                        )
                if elem.kind == "object_type" and mappings and include_mapping_elements:
                    mapping = index.mappings_by_type.get(UUID(elem.id))
                    if mapping is not None and str(mapping.id) in lookup and str(mapping.id) not in hits:
                        hits[str(mapping.id)] = RecallHit(
                            str(mapping.id),
                            {"by": "expansion", "via": {"id": hit.id, "relation": "object_mapping"}},
                        )
            elif elem.kind == "mapping":
                owner_id = elem.definition["type_id"]
                if owner_id in lookup and owner_id not in hits:
                    hits[owner_id] = RecallHit(
                        owner_id,
                        {"by": "expansion", "via": {"id": hit.id, "relation": "mapping_owner"}},
                    )
                for ds_id in elem.definition.get("dataset_ids", []):
                    if ds_id in lookup and ds_id not in hits:
                        hits[ds_id] = RecallHit(
                            ds_id,
                            {"by": "expansion", "via": {"id": hit.id, "relation": "mapping_dataset"}},
                        )
    ordered = sorted(hits.values(), key=lambda h: h.sort_key)
    kind_filter = set(kinds) if kinds else None
    items = [
        _content_item_summary(
            lookup[h.id], h.match, lookup, draft, mappings=mappings, query=query
        )
        for h in ordered
        if not kind_filter or lookup[h.id].kind in kind_filter
    ]
    return items, retrieval, remaining_fragments(query, coverage)


def search_ontology(
    db,
    workspace_id,
    principal,
    options: OntologySearchRequest,
    settings,
    *,
    pinned_version_id=None,
    sources: Sequence[RecallSource] = DEFAULT_SOURCES,
):
    workspace = get_workspace(db, workspace_id)
    version_id = (
        pinned_version_id if pinned_version_id is not None else workspace.current_version_id
    )
    if version_id:
        try:
            version = current_version(db, workspace_id, version_id)
            snapshot = snapshot_of(version)
        except ServiceError as exc:
            if pinned_version_id is None:
                raise
            raise ServiceError(
                "固定发布版已不可用", code="version_unavailable", status_code=404
            ) from exc
    else:
        snapshot = empty_snapshot(workspace_id)
    context = [
        workspace_id,
        version_id or None,
        "search_ontology",
        options.model_dump(mode="json", exclude={"cursor"}),
        authorization_fingerprint(db, workspace_id, principal),
    ]
    offset, section = decode_cursor(settings, options.cursor, context)
    if options.cursor:
        mode = section.get("retrieval") if isinstance(section, dict) else None
        if (
            not isinstance(section, dict)
            or section.get("kind") != "ontology_search"
            or not isinstance(mode, dict)
            or set(mode) != {"keyword", "vector"}
            or any(type(value) is not bool for value in mode.values())
            or any(
                enabled and not any(source.name == name for source in sources)
                for name, enabled in mode.items()
            )
        ):
            raise ServiceError(
                "游标召回方式无效或已不可用", code="INVALID_CURSOR", status_code=422
            )
        sources = tuple(source for source in sources if mode[source.name])
    items, retrieval, unmatched = retrieve(
        options.query,
        read_context(version).draft if version_id else CoreDraft.model_validate(snapshot),
        mappings=can_read_mappings(db, workspace_id, principal),
        kinds=options.kinds,
        expand=options.expand,
        sources=sources,
    )
    page = []
    for item in items[offset : offset + options.limit]:
        if page and len(json.dumps([*page, item], ensure_ascii=False).encode()) > 55_000:
            break
        page.append(item)
    end = offset + len(page)
    cursor = (
        encode_cursor(
            settings, context, end, {"kind": "ontology_search", "retrieval": retrieval}
        )
        if end < len(items)
        else None
    )
    response = {
        "workspace_id": workspace_id,
        "version_id": version_id or None,
        "version_number": version.version_number if version_id else None,
        "items": page,
        "total": len(items),
        "next_cursor": cursor,
        "retrieval": retrieval,
        "unmatched_terms": unmatched,
    }
    # Both text and structuredContent appear on the MCP wire.
    if len(json.dumps(response, ensure_ascii=False).encode()) > 120_000:
        raise ServiceError(
            "当前投影超过单页预算，请缩小 limit", code="response_too_large", status_code=422
        )
    return OntologySearchRead.model_validate(response).model_dump(
        mode="json", exclude_unset=True
    )
