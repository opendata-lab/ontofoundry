import type { Dataset, Draft, LinkType, Metric, ObjectType, Property, Rule } from "../api/types";
import { byId, mappingFor } from "./coreModel";
import type { InspectableKind } from "./elementKinds";

function sameJson(a: unknown, b: unknown): boolean {
  return JSON.stringify(a ?? null) === JSON.stringify(b ?? null);
}

function diffKeys<T extends object>(base: T | undefined, current: T | undefined, keys: readonly (keyof T)[]): Set<string> {
  const dirty = new Set<string>();
  if (!base || !current) return dirty;
  for (const key of keys) {
    if (!sameJson(base[key], current[key])) dirty.add(String(key));
  }
  return dirty;
}

const OBJECT_FIELDS = [
  "display_name",
  "name",
  "description",
  "extends",
  "derived_by",
  "title_property_id",
  "synonyms",
  "tags",
] as const satisfies readonly (keyof ObjectType)[];

const LINK_FIELDS = [
  "display_name",
  "name",
  "description",
  "synonyms",
  "tags",
  "source_type_id",
  "target_type_id",
  "multiplicity",
  "source_role_name",
  "target_role_name",
  "verbalizes",
  "data_join",
] as const satisfies readonly (keyof LinkType)[];

const DATASET_FIELDS = [
  "display_name",
  "name",
  "description",
  "source_kind",
  "connection_id",
  "schema_name",
  "table_name",
  "query_sql",
  "snapshot_date_column",
] as const satisfies readonly (keyof Dataset)[];

const METRIC_COMMON_FIELDS = ["display_name", "name", "description", "synonyms", "kind"] as const;

export function diffObjectFields(base: ObjectType | undefined, current: ObjectType | undefined): Set<string> {
  return diffKeys(base, current, OBJECT_FIELDS);
}

export function diffLinkFields(base: LinkType | undefined, current: LinkType | undefined): Set<string> {
  return diffKeys(base, current, LINK_FIELDS);
}

export function diffDatasetFields(base: Dataset | undefined, current: Dataset | undefined): Set<string> {
  return diffKeys(base, current, DATASET_FIELDS);
}

export function diffMetricFields(base: Metric | undefined, current: Metric | undefined): Set<string> {
  const dirty = new Set<string>();
  if (!base || !current) return dirty;
  for (const key of METRIC_COMMON_FIELDS) {
    if (!sameJson(base[key], current[key])) dirty.add(key);
  }
  const extraKeys = [
    "dataset_id",
    "aggregation",
    "measure",
    "filters",
    "numerator_id",
    "denominator_id",
    "expression",
    "value_kind",
    "time_field",
  ] as const;
  const baseRec = base as unknown as Record<string, unknown>;
  const currentRec = current as unknown as Record<string, unknown>;
  for (const key of extraKeys) {
    if (!sameJson(baseRec[key], currentRec[key])) dirty.add(key);
  }
  return dirty;
}

function countListChanges<T extends { id: string }>(baseList: T[], currentList: T[]): number {
  const baseMap = new Map(baseList.map((item) => [item.id, item]));
  const currentMap = new Map(currentList.map((item) => [item.id, item]));
  let count = 0;
  for (const [id, item] of currentMap) {
    const prev = baseMap.get(id);
    if (!prev || !sameJson(prev, item)) count += 1;
  }
  for (const id of baseMap.keys()) {
    if (!currentMap.has(id)) count += 1;
  }
  return count;
}

function ownRules(draft: Draft, kind: "object_type" | "link_type", elementId: string): Rule[] {
  if (kind === "link_type") {
    return draft.rules.filter((r) => r.owner_kind === "link_type" && r.owner_id === elementId);
  }
  const ownPropIds = new Set(draft.properties.filter((p) => p.owner_type_id === elementId).map((p) => p.id));
  return draft.rules.filter(
    (r) => (r.owner_kind === "object_type" && r.owner_id === elementId) || (r.owner_kind === "property" && ownPropIds.has(r.owner_id)),
  );
}

function countMappingChanges(baseDraft: Draft, currentDraft: Draft, objectId: string): number {
  const baseMap = mappingFor(baseDraft, objectId);
  const currentMap = mappingFor(currentDraft, objectId);
  if (sameJson(baseMap, currentMap)) return 0;
  if (!baseMap || !currentMap) return 1;
  let count = 0;
  if (!sameJson(baseMap.sources, currentMap.sources) || baseMap.membership_source_id !== currentMap.membership_source_id) {
    count += 1;
  }
  const fieldNames = new Set([...Object.keys(baseMap.fields), ...Object.keys(currentMap.fields)]);
  for (const field of fieldNames) {
    if (!sameJson(baseMap.fields[field], currentMap.fields[field])) count += 1;
  }
  const linkIds = new Set([
    ...Object.keys(baseMap.inherited_link_bindings),
    ...Object.keys(currentMap.inherited_link_bindings),
  ]);
  for (const linkId of linkIds) {
    if (!sameJson(baseMap.inherited_link_bindings[linkId], currentMap.inherited_link_bindings[linkId])) count += 1;
  }
  return count;
}

/** Counts unsaved field and sub-item modifications for the inspected element aggregate. */
export function countElementChanges(
  baseDraft: Draft | null | undefined,
  currentDraft: Draft | null | undefined,
  kind: InspectableKind,
  elementId: string | undefined,
): number {
  if (!baseDraft || !currentDraft || !elementId || kind === "action") return 0;
  if (kind === "object_type") {
    const base = byId(baseDraft.object_types, elementId);
    const current = byId(currentDraft.object_types, elementId);
    if (!current) return 0;
    if (!base) return 1;
    const baseProps: Property[] = baseDraft.properties.filter((p) => p.owner_type_id === elementId);
    const currentProps: Property[] = currentDraft.properties.filter((p) => p.owner_type_id === elementId);
    return (
      diffObjectFields(base, current).size +
      countListChanges(baseProps, currentProps) +
      countMappingChanges(baseDraft, currentDraft, elementId) +
      countListChanges(ownRules(baseDraft, "object_type", elementId), ownRules(currentDraft, "object_type", elementId))
    );
  }
  if (kind === "link_type") {
    const base = byId(baseDraft.link_types, elementId);
    const current = byId(currentDraft.link_types, elementId);
    if (!current) return 0;
    if (!base) return 1;
    return (
      diffLinkFields(base, current).size +
      countListChanges(ownRules(baseDraft, "link_type", elementId), ownRules(currentDraft, "link_type", elementId))
    );
  }
  if (kind === "metric") {
    const base = byId(baseDraft.metrics, elementId);
    const current = byId(currentDraft.metrics, elementId);
    if (!current) return 0;
    if (!base) return 1;
    return diffMetricFields(base, current).size;
  }
  const base = byId(baseDraft.datasets, elementId);
  const current = byId(currentDraft.datasets, elementId);
  if (!current) return 0;
  if (!base) return 1;
  return diffDatasetFields(base, current).size + (sameJson(base.columns, current.columns) ? 0 : 1);
}
