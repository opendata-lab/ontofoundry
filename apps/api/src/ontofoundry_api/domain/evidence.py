"""Evidence integrity, shared by proposal parsing and draft saves.

Material evidence must point at a stored material of the same workspace, carry
its content hash, and quote text that is really on the cited lines. Manual
evidence is a member vouching for a fact: its author and time are written by
the server, entries are immutable once saved, and only their author may remove
them from an element that still exists.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from ontofoundry_api.domain.canonical import canonical
from ontofoundry_api.domain.models import COLLECTIONS

EVIDENCE_COLLECTIONS = tuple(COLLECTIONS.values())

MaterialLookup = Callable[[str], tuple[str, list[str]] | None]
"""material_id -> (sha256, text lines) within one workspace, or None."""


class EvidenceError(ValueError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        element_id: str | None = None,
        field_path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.element_id = element_id
        self.field_path = field_path


def _join_evidence_path(prefix: str | None, leaf: str) -> str:
    if not prefix:
        return leaf
    return f"{prefix}/{leaf}" if leaf else prefix


def check_material_evidence(
    evidence: dict,
    lookup: MaterialLookup,
    where: str,
    *,
    element_id: str | None = None,
    path_prefix: str | None = None,
) -> None:
    material_id = evidence.get("material_id")
    if not isinstance(material_id, str) or not material_id.strip():
        raise EvidenceError(
            "EVIDENCE_INVALID",
            f"{where}：材料证据缺少有效的 material_id",
            element_id=element_id,
            field_path=_join_evidence_path(path_prefix, "material_id"),
        )
    found = lookup(material_id)
    if found is None:
        raise EvidenceError(
            "EVIDENCE_INVALID",
            f"{where}：材料 {material_id} 不属于当前空间",
            element_id=element_id,
            field_path=_join_evidence_path(path_prefix, "material_id"),
        )
    sha, lines = found
    if evidence.get("material_sha256") != sha:
        raise EvidenceError(
            "EVIDENCE_INVALID",
            f"{where}：材料哈希缺失或与已保存的材料不一致",
            element_id=element_id,
            field_path=_join_evidence_path(path_prefix, "material_sha256"),
        )
    locator = evidence.get("locator")
    if not isinstance(locator, dict):
        raise EvidenceError(
            "EVIDENCE_INVALID",
            f"{where}：材料证据缺少有效的 locator",
            element_id=element_id,
            field_path=_join_evidence_path(path_prefix, "locator"),
        )
    start, end = locator.get("line_start"), locator.get("line_end")
    if (
        isinstance(start, bool)
        or not isinstance(start, int)
        or isinstance(end, bool)
        or not isinstance(end, int)
    ):
        raise EvidenceError(
            "EVIDENCE_INVALID",
            f"{where}：材料证据 locator 缺少有效的整数 line_start / line_end",
            element_id=element_id,
            field_path=_join_evidence_path(path_prefix, "locator"),
        )
    if start < 1 or end < start or end > len(lines):
        raise EvidenceError(
            "EVIDENCE_INVALID",
            f"{where}：证据行号超出材料范围",
            element_id=element_id,
            field_path=_join_evidence_path(path_prefix, "locator"),
        )
    quote = " ".join((evidence.get("quote") or "").split())
    window = " ".join(" ".join(lines[start - 1 : end]).split())
    if quote and quote not in window:
        raise EvidenceError(
            "EVIDENCE_INVALID",
            f"{where}：引用原文与材料第 {start}–{end} 行不符",
            element_id=element_id,
            field_path=_join_evidence_path(path_prefix, "quote"),
        )


def _evidence_by_element(
    draft: dict[str, Any], collections=EVIDENCE_COLLECTIONS
) -> dict[str, dict[str, dict]]:
    return {
        str(element["id"]): {str(e["id"]): e for e in element.get("evidence") or []}
        for collection in collections
        for element in draft.get(collection) or []
    }


def reconcile_draft_evidence(
    previous: dict[str, Any],
    draft: dict[str, Any],
    *,
    lookup: MaterialLookup,
    actor_id: str,
    now: datetime,
    collections=EVIDENCE_COLLECTIONS,
    preserve_manual_evidence: bool = False,
) -> dict[str, Any]:
    """Check a draft about to be saved against the stored one; stamp new
    manual evidence with the author and time. Returns the draft to store."""
    before = _evidence_by_element(previous, collections)
    owners = {eid: owner for owner, entries in before.items() for eid in entries}
    for collection in collections:
        for element in draft.get(collection) or []:
            element_id = str(element["id"])
            old = before.get(element_id, {})
            ids = [str(e["id"]) for e in element.get("evidence") or []]
            if len(ids) != len(set(ids)):
                raise EvidenceError(
                    "EVIDENCE_ID_DUPLICATE",
                    f"{collection}[{element_id}]：证据 id 重复",
                    element_id=element_id,
                    field_path="evidence",
                )
            kept_ids = set()
            for position, evidence in enumerate(element.get("evidence") or []):
                evidence_id = str(evidence["id"])
                if evidence_id in owners and owners[evidence_id] != element_id:
                    raise EvidenceError(
                        "EVIDENCE_ID_DUPLICATE",
                        "证据 UUID 不能转移到其他元素",
                        element_id=element_id,
                        field_path=f"evidence/{position}/id",
                    )
                kept_ids.add(evidence_id)
                where = f"{collection}[{element_id}].evidence[{position}]"
                unchanged = evidence_id in old and canonical(old[evidence_id]) == canonical(
                    evidence
                )
                if evidence.get("kind") == "manual":
                    if evidence_id in old:
                        if not unchanged:
                            raise EvidenceError(
                                "MANUAL_EVIDENCE_IMMUTABLE",
                                f"{where}：人工证据保存后不能修改",
                                element_id=element_id,
                                field_path=f"evidence/{position}",
                            )
                        continue
                    if not (
                        preserve_manual_evidence
                        and evidence.get("created_by")
                        and evidence.get("created_at")
                    ):
                        evidence["created_by"] = actor_id
                        evidence["created_at"] = now.isoformat()
                    continue
                if not unchanged:
                    check_material_evidence(
                        evidence,
                        lookup,
                        where,
                        element_id=element_id,
                        path_prefix=f"evidence/{position}",
                    )
            for evidence_id, evidence in old.items():
                if (
                    evidence_id not in kept_ids
                    and evidence.get("kind") == "manual"
                    and evidence.get("created_by") != actor_id
                ):
                    raise EvidenceError(
                        "MANUAL_EVIDENCE_IMMUTABLE",
                        f"{collection}[{element_id}]：不能删除他人录入的人工证据",
                        element_id=element_id,
                        field_path="evidence",
                    )
    return draft
