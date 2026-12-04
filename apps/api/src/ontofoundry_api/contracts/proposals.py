"""Strict core-1 proposal contract and pure, whole-batch parsing."""

from __future__ import annotations

import hashlib
import json
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID, uuid5

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from ontofoundry_api.contracts.proposal_diagnostics import diagnostic, schema_diagnostic
from ontofoundry_api.domain.canonical import canonical, domain_sha256, element_sha256
from ontofoundry_api.domain.core import CoreDraft, MaterialEvidence
from ontofoundry_api.domain.dependencies import (
    reference_index,
    strict_equal,
    validate_candidate_graph,
)
from ontofoundry_api.domain.evidence import (
    EvidenceError,
    MaterialLookup,
    check_material_evidence,
)
from ontofoundry_api.domain.graph import read_only_index
from ontofoundry_api.domain.instances import (
    INSTANCE_KINDS,
    baseline_elements,
    combined_snapshot,
    definitions,
    instance_hash,
    instance_references,
    validate_instances,
)
from ontofoundry_api.domain.models import (
    COLLECTIONS,
    ELEMENT_MODELS,
    PROPOSAL_COLLECTIONS,
    ElementKind,
    OntologyDraft,
)

SCHEMA_VERSION = "ontofoundry.proposals/v1"
MAX_ITEMS = 500
CLIENT_REF_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$"
_UUID = {"type": "string", "format": "uuid"}
_CLIENT_REF = {
    "type": "object",
    "properties": {"client_ref": {"type": "string", "pattern": CLIENT_REF_PATTERN}},
    "required": ["client_ref"],
    "additionalProperties": False,
}
_REF = {"anyOf": [_UUID, _CLIENT_REF]}


class TableEvidenceInput(BaseModel):
    """Submission-only shorthand; persisted evidence is always MaterialEvidence."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["table"]
    ref: str = Field(pattern=r"^t[1-9][0-9]*(?:\..+)?$", max_length=500)
    quote: str = Field(min_length=1, max_length=2000)


class ProposalContractError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ProposalContractErrors(ProposalContractError):
    """Every independently broken item of one parsing stage (SC-06)."""

    def __init__(self, problems: list[tuple[str, str]]):
        super().__init__(problems[0][0], "\n".join(message for _, message in problems))
        self.problems = problems


def _after_schema(kind):
    schema = TypeAdapter(ELEMENT_MODELS[kind]).json_schema(ref_template="#/$defs/{model}")
    defs = schema.pop("$defs", {})

    def transform(node, *, preserve_id=False):
        if not isinstance(node, dict):
            return
        for key, value in list(node.items()):
            if key == "properties":
                if not preserve_id:
                    value.pop("id", None)
                for name, definition in list(value.items()):
                    if name == "inherited_link_bindings":
                        value[name] = {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "link_type_id": _REF,
                                    "data_join": definition["additionalProperties"],
                                },
                                "required": ["link_type_id", "data_join"],
                                "additionalProperties": False,
                            },
                        }
                    elif name != "evidence":
                        references(definition)
            elif key == "required" and not preserve_id:
                node[key] = [x for x in value if x != "id"]
            elif isinstance(value, dict):
                transform(value)
            elif isinstance(value, list):
                for v in value:
                    transform(v)

    def references(node):
        if isinstance(node, dict):
            if node.get("format") == "uuid":
                node.clear()
                node.update(deepcopy(_REF))
            else:
                for v in node.values():
                    references(v)
        elif isinstance(node, list):
            for v in node:
                references(v)

    transform(schema)
    for name, definition in defs.items():
        if name not in ("ManualEvidence", "MaterialEvidence", "EvidenceLocator"):
            # MappingSource.id is a caller-defined local source name, not a
            # server-assigned core element UUID.
            transform(definition, preserve_id=name == "MappingSource")
    # Evidence ids and material hashes are the receiver's to assign (SC-08);
    # authorship is checked separately.
    if "MaterialEvidence" in defs:
        for name in ("id", "material_sha256"):
            if name in defs["MaterialEvidence"]["required"]:
                defs["MaterialEvidence"]["required"].remove(name)
    if "MaterialEvidence" in defs:
        defs["TableEvidenceInput"] = TableEvidenceInput.model_json_schema()

        def add_table_variant(node):
            if isinstance(node, dict):
                if node.get("discriminator", {}).get("propertyName") == "kind" and "material" in node["discriminator"].get("mapping", {}):
                    node["discriminator"]["mapping"]["table"] = "#/$defs/TableEvidenceInput"
                    node["oneOf"].append({"$ref": "#/$defs/TableEvidenceInput"})
                for child in list(node.values()):
                    add_table_variant(child)
            elif isinstance(node, list):
                for child in node:
                    add_table_variant(child)

        add_table_variant(schema)
        for definition in defs.values():
            add_table_variant(definition)
    renamed = json.loads(
        json.dumps({"schema": schema, "defs": defs}).replace("#/$defs/", "#/$defs/After")
    )
    return {
        "schema": renamed["schema"],
        "defs": {"After" + k: v for k, v in renamed["defs"].items()},
    }


def result_schema():
    defs, variants = {}, []
    for kind in ElementKind:
        after = _after_schema(kind)
        defs.update(after["defs"])
        defs[f"{kind.value}_after"] = after["schema"]
        variants.append(
            {
                "properties": {
                    "target_kind": {"const": kind.value},
                    "after": {
                        "anyOf": [{"$ref": f"#/$defs/{kind.value}_after"}, {"type": "null"}]
                    },
                }
            }
        )
    item = {
        "type": "object",
        "properties": {
            "client_ref": {"type": "string", "pattern": CLIENT_REF_PATTERN},
            "operation": {"enum": ["create", "update", "delete"]},
            "target_kind": {"enum": [k.value for k in ElementKind]},
            "target_id": {"anyOf": [_UUID, {"type": "null"}]},
            "after": {},
            "field_changes": {
                "type": "array",
                "maxItems": 200,
                "items": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "before": {}, "after": {}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
            "evidence": {
                "type": "array",
                "maxItems": 50,
                "items": {"oneOf": [{"$ref": "#/$defs/AfterMaterialEvidence"}, {"$ref": "#/$defs/AfterTableEvidenceInput"}]},
            },
            "depends_on": {
                "type": "array",
                "maxItems": 50,
                "items": {"type": "string", "pattern": CLIENT_REF_PATTERN},
            },
            "reason": {"type": "string", "maxLength": 2000},
        },
        "required": ["operation", "target_kind"],
        "additionalProperties": False,
        "oneOf": variants,
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://ontofoundry.local/schemas/ontofoundry.proposals.v1.json",
        "title": SCHEMA_VERSION,
        "type": "object",
        # SC-08: only the items; the run identity and pinned facts are the
        # platform's, taken from the run the submission is authenticated for.
        "properties": {
            "items": {
                "type": "array",
                "maxItems": MAX_ITEMS,
                "items": {"$ref": "#/$defs/item"},
            },
        },
        "required": ["items"],
        "additionalProperties": False,
        "$defs": {**defs, "item": item},
    }


@dataclass(frozen=True)
class RunContext:
    """What the run was pinned to when it started (design §6.2)."""

    workspace_id: str
    session_id: str
    run_token: str
    base_version_id: str | None
    base_version_sha256: str
    source_session_revision: int
    source_draft_sha256: str
    draft: dict[str, Any]  # the pinned session draft
    instance_baseline: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedItem:
    id: str
    ordinal: int
    client_ref: str | None
    operation: str
    target_kind: str
    target_id: str
    expected_target_hash: str | None
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    field_changes: list[dict[str, Any]]
    evidence: list[dict[str, Any]]
    reason: str
    fingerprint: str
    depends_on: list[str] = field(default_factory=list)
    atomic_group_id: str | None = None
    expected_instance_revision: int | None = None
    status: str = "pending"
    status_reason: str = ""


@dataclass
class ParsedBatch:
    id: str
    result_sha256: str
    items: list[ParsedItem]


def result_digest(run_token: str, raw: bytes) -> str:
    """A result is identified within its run: two runs may submit the same items
    (SC-08 removed the run header that used to make the bytes differ)."""
    return hashlib.sha256(run_token.encode() + b"\n" + raw).hexdigest()


def batch_id_for(session_id: str, run_token: str) -> str:
    return str(uuid5(UUID(session_id), f"proposal-batch:{run_token}"))


def create_target_id(batch_id: str, client_ref: str) -> str:
    return str(uuid5(UUID(batch_id), f"create:{client_ref}"))


def item_fingerprint(operation, target_kind, target_id, after):
    return domain_sha256(
        {
            "operation": operation,
            "target_kind": target_kind,
            "target_id": target_id,
            "after": after,
        }
    )


def walk_references(kind, value, resolve):
    """Resolve only core references at paths defined by the element's type."""
    result = deepcopy(value)

    def refs(node, *names):
        for name in names:
            if node.get(name) is not None:
                node[name] = resolve(node[name])

    def path(node):
        refs(node, "property_id")
        for step in node.get("links", []):
            refs(step, "link_type_id")

    def join(node):
        if node is None:
            return
        if node["kind"] == "direct":
            for name in ("source_property_ids", "target_property_ids"):
                node[name] = [resolve(v) for v in node[name]]
        else:
            refs(node, "dataset_id")
            for side in ("source_key", "target_key"):
                key_node = node.get(side)
                if isinstance(key_node, dict) and key_node.get("kind") == "properties":
                    key_node["property_ids"] = [
                        resolve(v) for v in key_node["property_ids"]
                    ]

    if kind == "object_type":
        refs(result, "extends", "title_property_id")
        for branch in result.get("derived_by", []):
            for condition in branch.get("conditions", []):
                path(condition["path"])
    elif kind == "property":
        refs(result, "owner_type_id", "value_type_id")
    elif kind == "link_type":
        refs(result, "source_type_id", "target_type_id")
        join(result.get("data_join"))
    elif kind == "rule":
        refs(result, "owner_id")
    elif kind == "metric":
        refs(result, "dataset_id", "numerator_id", "denominator_id")
        for name in ("measure", "time_field"):
            if result.get(name) is not None:
                refs(result[name], "dataset_id")
        for condition in result.get("filters", []):
            refs(condition["column"], "dataset_id")
    elif kind == "mapping":
        refs(result, "type_id")
        for source in result.get("sources", []):
            refs(source, "dataset_id")
        # Field keys are property technical names; binding values contain only
        # local source names or expressions, never core element references.
        inherited = result.get("inherited_link_bindings", [])
        entries = (
            ((e["link_type_id"], e["data_join"]) for e in inherited)
            if isinstance(inherited, list)
            else inherited.items()
        )
        result["inherited_link_bindings"] = {}
        for identity, binding in entries:
            join(binding)
            result["inherited_link_bindings"][resolve(identity)] = binding
    elif kind == "material_object":
        refs(result, "type_id")
    elif kind == "material_link":
        refs(result, "type_id", "source_id", "target_id")
    elif kind == "action":
        refs(result, "target_type_id")
        for param in result.get("parameters", []):
            refs(param, "value_type_id")
        for effect in result.get("effects", []):
            effect_kind = effect.get("kind")
            if effect_kind == "set_property":
                refs(effect, "property_id")
            elif effect_kind in ("add_link", "remove_link"):
                refs(effect, "link_type_id")
            elif effect_kind == "create_object":
                refs(effect, "object_type_id")
    return result


# Proposal kinds with unique `name` namespaces where simultaneous name swaps
# must be grouped into one atomic decision (excludes mapping and instance kinds).
NAMED_PROPOSAL_KINDS = frozenset(
    {
        "object_type",
        "value_type",
        "property",
        "link_type",
        "rule",
        "metric",
        "dataset",
        "action",
    }
)


def apply_items(draft, items):
    """The draft with each item applied: updates stay where the element was,
    creates are appended, deletes are removed."""
    candidate = deepcopy(draft)
    positions: dict[str, dict[str, int]] = {}
    dirty_deletes: set[str] = set()
    for item in items:
        collection = PROPOSAL_COLLECTIONS[ElementKind(item.target_kind)]
        elements = candidate.get(collection)
        if elements is None:
            elements = []
            candidate[collection] = elements
        pos = positions.get(collection)
        if pos is None:
            pos = {e["id"]: idx for idx, e in enumerate(elements)}
            positions[collection] = pos
        at = pos.get(item.target_id)
        if at is None:
            if item.after is not None:
                pos[item.target_id] = len(elements)
                elements.append(deepcopy(item.after))
        elif item.after is None:
            elements[at] = None
            del pos[item.target_id]
            dirty_deletes.add(collection)
        else:
            elements[at] = deepcopy(item.after)
    for collection in dirty_deletes:
        candidate[collection] = [e for e in candidate[collection] if e is not None]
    return candidate


def group_items(
    draft,
    items,
    *,
    references_resolved=False,
    validate_per_group: bool | Literal["mutations"] = True,
):
    """Group cyclic references and edits requiring simultaneous final-graph validation."""
    proposed = _validate_group(draft, items, references_resolved=references_resolved)
    references_resolved = True
    before = read_only_index(CoreDraft.model_validate(definitions(draft)))
    candidate = read_only_index(CoreDraft.model_validate(definitions(proposed)))
    objects = proposed.get("material_objects", [])
    links = proposed.get("material_links", [])
    final = {e["id"]: e for c in PROPOSAL_COLLECTIONS.values() for e in proposed.get(c, [])}
    by_target = {i.target_id: i for i in items}
    previous_evidence = {
        str(e.id): str(item.id)
        for c in COLLECTIONS.values()
        for item in getattr(before, c)
        for e in getattr(item, "evidence", [])
    }
    for c in COLLECTIONS.values():
        for element in getattr(candidate, c):
            for evidence in getattr(element, "evidence", []):
                if str(evidence.id) in previous_evidence and previous_evidence[
                    str(evidence.id)
                ] != str(element.id):
                    raise ValueError("证据 UUID 不能转移归属")
    # Discover references per owner even when another proposed element is invalid.
    # Structural references remain available when expression resolution fails.
    refs = {}
    for element in objects:
        with suppress(ValueError, KeyError):
            refs.update(instance_references(candidate, [element], []))
    refs.update(instance_references(candidate, [], links))
    def_owner_ids = {
        UUID(item.target_id)
        for item in items
        if item.after is not None and item.target_kind not in INSTANCE_KINDS
    }
    if def_owner_ids:
        try:
            refs.update(reference_index(candidate, owner_ids=def_owner_ids))
        except (ValueError, KeyError):
            for owner_id in def_owner_ids:
                with suppress(ValueError, KeyError):
                    refs.update(reference_index(candidate, owner_ids={owner_id}))
    deps = {i.id: set(i.depends_on) for i in items}
    for item in items:
        if item.after is not None:
            item.after = final[item.target_id]
            item.fingerprint = item_fingerprint(
                item.operation, item.target_kind, item.target_id, item.after
            )

            def dependency(value, _item_id=item.id):
                proposed_item = by_target.get(str(value))
                if proposed_item and proposed_item.id != _item_id:
                    deps[_item_id].add(proposed_item.id)
                return value

            walk_references(item.target_kind, item.after, dependency)
        for ref in refs.get(UUID(item.target_id), ()):
            dependency_item = by_target.get(str(ref.target_id))
            if dependency_item and dependency_item.id != item.id:
                deps[item.id].add(dependency_item.id)
    original = {e["id"]: e for c in PROPOSAL_COLLECTIONS.values() for e in draft.get(c, [])}
    # Renames and deletions must include the changed reverse references. A
    # partial accept must never leave an old textual name dangling.
    old_refs = {
        **reference_index(before),
        **instance_references(
            before, draft.get("material_objects", []), draft.get("material_links", [])
        ),
    }
    for owner, references in old_refs.items():
        for reference in references:
            changed = by_target.get(str(reference.target_id))
            if changed is None:
                continue
            previous = original.get(changed.target_id, {})
            renamed = changed.after is not None and any(
                previous.get(k) != changed.after.get(k) for k in ("name",) if k in previous
            )
            needs_kind_sync = (
                changed.target_kind == "value_type"
                and changed.after is not None
                and previous.get("value_kind") != changed.after.get("value_kind")
                and (
                    reference.path == "value_type_id"
                    or reference.path.endswith(".value_type_id")
                )
            )
            if changed.operation == "delete" or renamed or needs_kind_sync:
                dependent = by_target.get(str(owner))
                if dependent and dependent.id != changed.id:
                    if needs_kind_sync and dependent.target_kind not in {"property", "action"}:
                        continue
                    deps[changed.id].add(dependent.id)
                    if needs_kind_sync:
                        # Group a value_type base-kind change with every referencing
                        # property/action parameter update, rebind or deletion into one atomic decision.
                        deps[dependent.id].add(changed.id)
    # Composite identity edits must be validated together: a prefix of a
    # multi-property identifier is not a valid single-property identifier.
    identity_edits = {}
    for item in items:
        if item.target_kind == "property":
            for element in (item.before, item.after):
                if element and element.get("identifier"):
                    identity_edits.setdefault(element["owner_type_id"], set()).add(item.id)
    for members in identity_edits.values():
        for identity in members:
            deps[identity].update(members - {identity})

    parent = {i.id: i.id for i in items}

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        parent[root(a)] = root(b)

    # A name exchange has no reference edge; detect collisions in its actual
    # core namespace, instead of grouping unrelated incomplete create items.
    def namespace(item, element):
        kind = item.target_kind
        owner = element.get(
            "owner_type_id", element.get("source_type_id", element.get("owner_id"))
        )
        if kind in {"property", "link_type"}:
            return ("property_link", owner)
        if kind in {"object_type", "value_type"}:
            # Validation keeps one English-name namespace for both.
            return ("type_name", None)
        if kind == "rule":
            return (kind, element["owner_kind"], owner)
        return (kind, owner)

    old_by_ns_name: dict[tuple[Any, str], list[ParsedItem]] = {}
    for other in items:
        previous = original.get(other.target_id)
        if previous is None or "name" not in previous:
            continue
        key = (namespace(other, previous), str(previous["name"]).casefold())
        old_by_ns_name.setdefault(key, []).append(other)
    for item in items:
        if (
            item.after is None
            or item.target_kind not in NAMED_PROPOSAL_KINDS
            or "name" not in item.after
        ):
            continue
        key = (namespace(item, item.after), str(item.after["name"]).casefold())
        for other in old_by_ns_name.get(key, ()):
            if item.id != other.id:
                deps[item.id].add(other.id)
                deps[other.id].add(item.id)

    # Iterative Tarjan SCCs compress true dependency cycles into atomic decisions
    # without hitting Python's recursion limit on large batches.
    next_index = 0
    indices, low, stack, active = {}, {}, [], set()
    for start in deps:
        if start in indices:
            continue
        call_stack = [(start, iter(deps[start]))]
        indices[start] = low[start] = next_index
        next_index += 1
        stack.append(start)
        active.add(start)
        while call_stack:
            node, neighbors = call_stack[-1]
            try:
                dep = next(neighbors)
            except StopIteration:
                call_stack.pop()
                if call_stack:
                    parent_node = call_stack[-1][0]
                    low[parent_node] = min(low[parent_node], low[node])
                if low[node] == indices[node]:
                    members = []
                    while True:
                        member = stack.pop()
                        active.remove(member)
                        members.append(member)
                        if member == node:
                            break
                    for member in members[1:]:
                        union(members[0], member)
                continue
            if dep not in indices:
                indices[dep] = low[dep] = next_index
                next_index += 1
                stack.append(dep)
                active.add(dep)
                call_stack.append((dep, iter(deps[dep])))
            elif dep in active:
                low[node] = min(low[node], indices[dep])

    groups = {}
    for item in items:
        groups.setdefault(root(item.id), []).append(item)
    for members in groups.values():
        group_id = (
            str(uuid5(UUID(members[0].id), "atomic-group")) if len(members) > 1 else None
        )
        for item in members:
            item.atomic_group_id = group_id
            item.depends_on = sorted(d for d in deps[item.id] if root(d) != root(item.id))

    if validate_per_group is False:
        if getattr(candidate, "_published_index", None) is not None:
            object.__delattr__(candidate, "_published_index")
        return candidate

    if validate_per_group == "mutations":
        has_mutations = any(item.operation != "create" for item in items)
        if not has_mutations:
            if getattr(candidate, "_published_index", None) is not None:
                object.__delattr__(candidate, "_published_index")
            return candidate

        def _is_pure_create(group_root: str) -> bool:
            return all(item.operation == "create" for item in groups[group_root])

        def _deps_satisfied(group_root: str, finished: set[str]) -> bool:
            return all(
                root(dep_id) in finished
                for item in groups[group_root]
                for dep_id in item.depends_on
            )

        def _pending_closure(target_roots: list[str], finished: set[str]) -> list[str]:
            order: list[str] = []
            seen: set[str] = set()

            def _visit_dep(gr: str) -> None:
                if gr in finished or gr in seen:
                    return
                seen.add(gr)
                for item in groups[gr]:
                    for dep_id in item.depends_on:
                        _visit_dep(root(dep_id))
                order.append(gr)

            for gr in target_roots:
                _visit_dep(gr)
            return order

        applied = deepcopy(draft)
        done: set[str] = set()
        merged_any = False
        ordered_roots = list(groups)

        def _apply_ready_creates() -> None:
            nonlocal applied
            progressed = True
            while progressed:
                progressed = False
                for gr in ordered_roots:
                    if gr in done or not _is_pure_create(gr) or not _deps_satisfied(gr, done):
                        continue
                    applied = apply_items(applied, groups[gr])
                    done.add(gr)
                    progressed = True

        _apply_ready_creates()
        while len(done) < len(ordered_roots):
            ready_mutations = [
                gr
                for gr in ordered_roots
                if gr not in done and not _is_pure_create(gr) and _deps_satisfied(gr, done)
            ]
            if not ready_mutations:
                # Fallback if any cyclic dependency remains after SCC compression.
                remaining = [gr for gr in ordered_roots if gr not in done]
                remaining_items = [item for gr in remaining for item in groups[gr]]
                applied = _validate_group(applied, remaining_items, references_resolved=True)
                for gr in remaining[1:]:
                    union(groups[remaining[0]][0].id, groups[gr][0].id)
                merged_any = merged_any or len(remaining) > 1
                done.update(remaining)
                break

            g = ready_mutations[0]
            try:
                applied = _validate_group(applied, groups[g], references_resolved=True)
                done.add(g)
                _apply_ready_creates()
                continue
            except ValueError:
                pass

            # Mutation group `g` failed on its own (e.g., migrating numerator and
            # denominator of a ratio metric together): find coupled peer group(s)
            # that make the intermediate draft valid and merge them into one atomic group.
            coupled_roots: list[str] | None = None
            checked_state = None
            for peer in ready_mutations[1:]:
                trial_items = [*groups[g], *groups[peer]]
                try:
                    checked_state = _validate_group(
                        applied, trial_items, references_resolved=True
                    )
                    coupled_roots = [g, peer]
                    break
                except ValueError:
                    continue

            if coupled_roots is None:
                # Grow a bundle over remaining mutation groups (and any remaining creates
                # if needed); guaranteed to succeed since the full batch already passed.
                pending_mutations = [
                    gr
                    for gr in ordered_roots
                    if gr not in done and gr != g and not _is_pure_create(gr)
                ]
                pending_creates = [
                    gr for gr in ordered_roots if gr not in done and _is_pure_create(gr)
                ]
                bundle = [g]
                for candidate_root in [*pending_mutations, *pending_creates]:
                    if candidate_root in bundle:
                        continue
                    bundle = _pending_closure([*bundle, candidate_root], done)
                    bundle_items = [item for gr in bundle for item in groups[gr]]
                    try:
                        checked_state = _validate_group(
                            applied, bundle_items, references_resolved=True
                        )
                        coupled_roots = bundle
                        break
                    except ValueError:
                        continue

                # Prune unrelated groups from multi-group bundles so only genuinely
                # coupled groups share an atomic_group_id.
                if coupled_roots is not None and len(coupled_roots) > 2:
                    pruned = list(coupled_roots)
                    for candidate_root in list(pruned):
                        if candidate_root == g:
                            continue
                        without = [gr for gr in pruned if gr != candidate_root]
                        # Ensure remaining groups don't depend on candidate_root.
                        without_set = set(without)
                        if any(
                            root(dep_id) == candidate_root
                            for gr in without
                            for item in groups[gr]
                            for dep_id in item.depends_on
                        ):
                            continue
                        if not all(
                            root(dep_id) in done or root(dep_id) in without_set
                            for gr in without
                            for item in groups[gr]
                            for dep_id in item.depends_on
                        ):
                            continue
                        try:
                            pruned_state = _validate_group(
                                applied,
                                [item for gr in without for item in groups[gr]],
                                references_resolved=True,
                            )
                            pruned = without
                            checked_state = pruned_state
                        except ValueError:
                            continue
                    coupled_roots = pruned

            assert coupled_roots is not None and checked_state is not None
            applied = checked_state
            for gr in coupled_roots[1:]:
                union(groups[coupled_roots[0]][0].id, groups[gr][0].id)
            merged_any = True
            done.update(coupled_roots)
            _apply_ready_creates()

        if merged_any:
            final_groups: dict[str, list[ParsedItem]] = {}
            for item in items:
                final_groups.setdefault(root(item.id), []).append(item)
            for members in final_groups.values():
                group_id = (
                    str(uuid5(UUID(members[0].id), "atomic-group"))
                    if len(members) > 1
                    else None
                )
                for item in members:
                    item.atomic_group_id = group_id
                    item.depends_on = sorted(
                        d for d in deps[item.id] if root(d) != root(item.id)
                    )
        return CoreDraft.model_validate(definitions(applied))

    by_id = {item.id: item for item in items}
    applied = deepcopy(draft)
    done = set()

    def apply_group(group):
        if group in done:
            return
        done.add(group)
        members = groups[group]
        dependencies = sorted(
            {d for i in members for d in i.depends_on}, key=lambda d: by_id[d].ordinal
        )
        for dep in dependencies:
            apply_group(root(dep))
        checked = _validate_group(applied, members, references_resolved=True)
        applied.clear()
        applied.update(checked)

    for group in groups:
        apply_group(group)
    return CoreDraft.model_validate(definitions(applied))


def _validate_group(draft, items, *, references_resolved):
    before = CoreDraft.model_validate(definitions(draft))
    proposed = apply_items(draft, items)
    candidate = (
        OntologyDraft.model_validate(definitions(proposed))
        if references_resolved
        else validate_candidate_graph(
            before, CoreDraft.model_validate(definitions(proposed))
        )
    )
    objects = proposed.get("material_objects", [])
    lookup = {o["id"]: o for o in objects}
    links = [
        i.after for i in items if i.target_kind == "material_link" and i.after is not None
    ]
    relevant = {
        i.target_id
        for i in items
        if i.target_kind == "material_object" and i.after is not None
    }
    relevant.update(
        identity for link in links for identity in (link["source_id"], link["target_id"])
    )
    validate_instances(candidate, [lookup[i] for i in relevant if i in lookup], links)
    final = candidate.model_dump(mode="json")
    original = {e["id"]: e for c in COLLECTIONS.values() for e in draft.get(c, [])}
    checked = {e["id"]: e for c in COLLECTIONS.values() for e in final.get(c, [])}
    untouched = set(original) - {i.target_id for i in items}
    if any(
        not strict_equal(checked.get(i), original[i]) for i in untouched if i in checked
    ):
        raise ValueError("引用改写涉及批次外元素，请显式补齐受影响提案")
    for item in items:
        if item.after is not None and item.target_kind not in INSTANCE_KINDS:
            item.after = checked[item.target_id]
            item.fingerprint = item_fingerprint(
                item.operation, item.target_kind, item.target_id, item.after
            )
    return {**proposed, **final}


def _fill_material_sha(evidence, material_lookup):
    """Evidence names a material by id and lines; the platform supplies its hash
    and, when no quote is written, the cited text (design §6: the agent need not
    copy it). Filled before the evidence id is derived, so ids stay stable."""
    found = material_lookup(str(evidence.get("material_id", "")))
    if not found:
        return
    if not evidence.get("material_sha256"):
        evidence["material_sha256"] = found[0]
    locator = evidence.get("locator")
    if not evidence.get("quote") and isinstance(locator, dict):
        start, end, lines = locator.get("line_start"), locator.get("line_end"), found[1]
        if isinstance(start, int) and isinstance(end, int) and 0 < start <= end <= len(lines):
            evidence["quote"] = " ".join(line.strip() for line in lines[start - 1 : end])[:2000]


def parse_result(
    raw: bytes, context: RunContext, material_lookup: MaterialLookup
) -> ParsedBatch:
    current_item = None
    current_pointer = "/"

    def fail(
        code, message, *, pointer=None, expected="符合固定上下文及当前提案契约", actual=None
    ):
        raise ProposalContractError(
            code,
            diagnostic(
                pointer or current_pointer,
                message,
                expected,
                actual if actual is not None else message,
                current_item,
            ),
        )

    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ProposalContractError(
            "RESULT_JSON_INVALID",
            diagnostic("/", "建模结果不是合法 JSON", "UTF-8 JSON 对象", type(exc).__name__),
        ) from exc
    errors = list(Draft202012Validator(result_schema()).iter_errors(data))
    if errors:
        raise ProposalContractError(
            "RESULT_SCHEMA_INVALID", schema_diagnostic(errors[0], result_schema(), data)
        )
    existing = {
        e["id"]: (k, e) for k, c in COLLECTIONS.items() for e in context.draft.get(c, [])
    }
    existing.update(
        {
            identity: (ElementKind(kind), element)
            for identity, (kind, element) in baseline_elements(
                context.instance_baseline
            ).items()
        }
    )
    instance_entries = {
        i["target_id"]: i for i in context.instance_baseline.get("items", [])
    }
    batch_id = batch_id_for(context.session_id, context.run_token)
    refs, targets, befores, hashes = {}, {}, {}, {}
    problems: list[tuple[str, str]] = []
    for n, item in enumerate(data["items"]):
        try:
            current_item, current_pointer = item, f"/items/{n}"
            ref = item.get("client_ref")
            if ref:
                if ref in refs:
                    fail(
                        "CLIENT_REF_DUPLICATE",
                        f"client_ref {ref} 重复",
                        pointer=current_pointer + "/client_ref",
                        expected="不重复的 client_ref",
                        actual=ref,
                    )
                refs[ref] = n
            if item["operation"] == "create":
                if (
                    not ref
                    or item.get("target_id") is not None
                    or item.get("after") is None
                ):
                    fail(
                        "OPERATION_SHAPE",
                        "新增必须有 client_ref 和 after，且无目标",
                        expected={"client_ref": "非空", "target_id": None, "after": "对象"},
                        actual={k: item.get(k) for k in ("client_ref", "target_id", "after")},
                    )
                targets[n] = create_target_id(batch_id, ref)
            else:
                target = item.get("target_id")
                if target not in existing:
                    fail(
                        "TARGET_NOT_FOUND",
                        "更新或删除的目标不在固定草稿中",
                        pointer=current_pointer + "/target_id",
                        expected="固定草稿中已有的 UUID",
                        actual=target,
                    )
                kind, current = existing[target]
                if kind.value != item["target_kind"]:
                    fail(
                        "TARGET_KIND_MISMATCH",
                        "目标类型不符",
                        pointer=current_pointer + "/target_kind",
                        expected=kind.value,
                        actual=item["target_kind"],
                    )
                if (item["operation"] == "update") != (item.get("after") is not None):
                    fail(
                        "OPERATION_SHAPE",
                        "更新必须有 after，删除不能有 after",
                        expected={"after": "对象" if item["operation"] == "update" else None},
                        actual={"after": item.get("after")},
                    )
                # SC-08: the agent no longer copies before or the target hash;
                # both come from the pinned context, and trial_apply still
                # compares them with the live state (optimistic concurrency).
                befores[n] = deepcopy(current)
                hashes[n] = (
                    instance_hash(current, instance_entries[target]["revision"])
                    if kind.value in INSTANCE_KINDS
                    else element_sha256(current, collection=COLLECTIONS[kind])
                )
                targets[n] = target
        except ProposalContractError as exc:
            # Report every independently broken item, not only the first.
            problems.append((exc.code, str(exc)))
    if problems:
        raise ProposalContractErrors(problems)
    if len(set(targets.values())) != len(targets):
        fail(
            "TARGET_DUPLICATE",
            "同一批次不能重复作用于同一目标",
            pointer="/items",
            expected="所有目标 UUID 不重复",
            actual=list(targets.values()),
        )
    ids = [str(uuid5(UUID(batch_id), f"item:{n}")) for n in targets]
    all_ids = set(existing) | set(targets.values())
    parsed = []
    for n, raw_item in enumerate(data["items"]):
        try:
            current_item, current_pointer = raw_item, f"/items/{n}"
            deps = set()

            def resolve(value, n=n, deps=deps):
                if isinstance(value, dict):
                    ref = value["client_ref"]
                    if ref not in refs or data["items"][refs[ref]]["operation"] != "create":
                        fail(
                            "CLIENT_REF_UNKNOWN",
                            f"未知新增引用 {ref}",
                            expected={
                                "可用新增引用": [
                                    k
                                    for k, v in refs.items()
                                    if data["items"][v]["operation"] == "create"
                                ]
                            },
                            actual=ref,
                        )
                    target_index = refs[ref]
                    if target_index != n:
                        deps.add(ids[target_index])
                    return targets[target_index]
                if str(value) not in all_ids:
                    fail(
                        "REFERENCE_UNKNOWN",
                        f"未知引用 {value}",
                        expected="固定草稿或本批新增的 UUID",
                        actual=value,
                    )
                return str(value)

            for ref in raw_item.get("depends_on", []):
                if ref not in refs:
                    fail(
                        "DEPENDENCY_UNKNOWN",
                        f"未知依赖 {ref}",
                        pointer=current_pointer + "/depends_on",
                        expected=list(refs),
                        actual=ref,
                    )
                deps.add(ids[refs[ref]])
            after = raw_item.get("after")
            if after is not None:
                after = walk_references(raw_item["target_kind"], after, resolve)
                after["id"] = targets[n]
            try:
                if after is not None:
                    for evidence in after.get("evidence", []):
                        if evidence["kind"] == "material":
                            _fill_material_sha(evidence, material_lookup)
                            evidence.setdefault(
                                "id", str(uuid5(UUID(targets[n]), canonical(evidence)))
                            )
                            check_material_evidence(evidence, material_lookup, "evidence")
                    after = (
                        TypeAdapter(ELEMENT_MODELS[ElementKind(raw_item["target_kind"])])
                        .validate_python(after)
                        .model_dump(mode="json")
                    )

                    def manual(e):
                        return sorted(
                            (v for v in (e or {}).get("evidence", []) if v["kind"] == "manual"),
                            key=lambda e: e["id"],
                        )

                    if manual(after) != manual(befores.get(n)):
                        fail(
                            "MANUAL_EVIDENCE_FORBIDDEN",
                            "智能体不能新增、修改或删除人工证据",
                            pointer=current_pointer + "/after/evidence",
                            expected=manual(befores.get(n)),
                            actual=manual(after),
                        )
                evidence = deepcopy(raw_item.get("evidence", []))
                for e in evidence:
                    _fill_material_sha(e, material_lookup)
                    e.setdefault("id", str(uuid5(UUID(targets[n]), canonical(e))))
                    MaterialEvidence.model_validate(e)
                    check_material_evidence(e, material_lookup, "evidence")
            except (ValueError, EvidenceError) as exc:
                if isinstance(exc, ProposalContractError):
                    raise
                raise ProposalContractError(
                    "ELEMENT_INVALID",
                    diagnostic(
                        current_pointer + "/after",
                        str(exc),
                        "有效元素与真实材料证据",
                        str(exc),
                        raw_item,
                    ),
                ) from exc
            parsed.append(
                ParsedItem(
                    ids[n],
                    n,
                    raw_item.get("client_ref"),
                    raw_item["operation"],
                    raw_item["target_kind"],
                    targets[n],
                    hashes.get(n),
                    befores.get(n),
                    after,
                    [] if raw_item["target_kind"] == "action" else raw_item.get("field_changes", []),
                    evidence,
                    raw_item.get("reason", ""),
                    item_fingerprint(
                        raw_item["operation"], raw_item["target_kind"], targets[n], after
                    ),
                    sorted(deps),
                )
            )
        except ProposalContractError as exc:
            # Report every independently broken item, not only the first.
            problems.append((exc.code, str(exc)))
    if problems:
        raise ProposalContractErrors(problems)
    try:
        for item in parsed:
            if item.target_kind in INSTANCE_KINDS and item.operation != "create":
                item.expected_instance_revision = instance_entries[item.target_id][
                    "revision"
                ]
        group_items(combined_snapshot(context.draft, context.instance_baseline), parsed)
    except ValueError as exc:
        raise ProposalContractError(
            "ELEMENT_INVALID",
            diagnostic(
                "/items", "候选图校验未通过", "完整合法的候选图", str(exc), graph=True
            ),
        ) from exc
    return ParsedBatch(batch_id, result_digest(context.run_token, raw), parsed)


def validate_draft_model(draft):
    return OntologyDraft.model_validate(draft)
