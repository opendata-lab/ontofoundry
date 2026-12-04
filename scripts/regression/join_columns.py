"""Resolve the ordered physical comparisons in a serialized modeling draft."""

from __future__ import annotations

from typing import Any

JoinLeg = tuple[str, str, tuple[tuple[str, str], ...]]
JoinSignature = tuple[JoinLeg, ...]


def table_key(dataset: dict) -> str:
    """Identify a physical table consistently across saved workspaces."""
    if dataset.get("source_kind", "table") != "table" or not dataset.get("table_name"):
        return ""
    table = dataset["table_name"]
    return f"{dataset['schema_name']}.{table}" if dataset.get("schema_name") else table


class DraftJoinColumns:
    def __init__(self, elements: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.tables = {eid: table_key(el) for (kind, eid), el in elements.items() if kind == "dataset"}
        self.objects = {eid: el for (kind, eid), el in elements.items() if kind == "object_type"}
        self.properties = {eid: el["name"] for (kind, eid), el in elements.items() if kind == "property"}
        self.mappings = {el.get("type_id"): el for (kind, _), el in elements.items() if kind == "mapping"}

    def _binding(self, type_id: str) -> tuple[dict, dict]:
        # Resolve inherited bindings from the saved JSON, without depending on the
        # API package or validating unrelated fields from an older draft.
        chain = []
        visited = set()
        while type_id and type_id not in visited:
            visited.add(type_id)
            mapping = self.mappings.get(type_id)
            if mapping:
                chain.append(mapping)
                if mapping.get("binding_mode", "independent") == "independent":
                    break
            type_id = self.objects.get(type_id, {}).get("extends")
        sources, fields = {}, {}
        for mapping in reversed(chain):
            sources.update({source["id"]: source for source in mapping.get("sources") or []})
            fields.update(mapping.get("fields") or {})
        return sources, fields

    def _endpoint(self, type_id: str, key: dict) -> tuple[str, list[str]]:
        sources, fields = self._binding(type_id)
        if key.get("kind") == "mapping_key":
            main = sources.get("main", {})
            return self.tables.get(main.get("dataset_id"), ""), main.get("key_columns") or []
        if key.get("kind") != "properties":
            return "", []
        bindings = [fields.get(self.properties.get(prop_id), {}) for prop_id in key.get("property_ids") or []]
        if not bindings or any(binding.get("kind") != "column" for binding in bindings):
            return "", []
        source_ids = {binding.get("source_id") for binding in bindings}
        if len(source_ids) != 1:
            return "", []
        source = sources.get(source_ids.pop(), {})
        return self.tables.get(source.get("dataset_id"), ""), [binding.get("column") for binding in bindings]

    @staticmethod
    def _leg(left: tuple[str, list[str]], right: tuple[str, list[str]]) -> JoinLeg | None:
        left_table, left_columns = left
        right_table, right_columns = right
        if not (
            left_table and right_table and left_columns and all(left_columns) and all(right_columns)
            and len(left_columns) == len(right_columns)
        ):
            return None
        return left_table, right_table, tuple(zip(left_columns, right_columns, strict=True))

    def resolve(self, link: dict) -> JoinSignature | None:
        join = link.get("data_join")
        if not isinstance(join, dict):
            return None
        if join.get("kind") == "direct":
            ends = [
                self._endpoint(link.get(f"{side}_type_id"), {
                    "kind": "properties", "property_ids": join.get(f"{side}_property_ids"),
                })
                for side in ("source", "target")
            ]
            leg = self._leg(*ends)
            return (leg,) if leg else None
        if join.get("kind") == "mapping_table":
            bridge = self.tables.get(join.get("dataset_id"), "")
            legs = [
                self._leg(
                    (bridge, join.get(f"{side}_columns") or []),
                    self._endpoint(link.get(f"{side}_type_id"), join.get(f"{side}_key") or {}),
                )
                for side in ("source", "target")
            ]
            if legs[0] and legs[1]:
                return legs[0], legs[1]
        return None
