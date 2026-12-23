import { displayName } from "../../lib/coreModel";
import { Alert, Breadcrumb, Button, ConfigProvider, Modal, Spin, Tabs, Tag, Tooltip, Typography } from "antd";
import { Box, Database, GitBranch, Maximize2, Minimize2, Pencil, Save, Sigma, Zap } from "lucide-react";
import { useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { Link } from "react-router-dom";
import { ApiError, api, modelingApi, publishApi } from "../../api/client";
import {
  COLLECTION_BY_KIND,
  type Action,
  type AffectedItem,
  type Dataset,
  type Draft,
  type DraftIssue,
  type LinkType,
  type Metric,
  type ModelingSession,
  type ObjectType,
  type SessionElementSave,
  type SessionElementSaveImpact,
  type SessionElementSavePreview,
  type TargetKind,
} from "../../api/types";
import { PageTabContext, usePageActive } from "../../hooks/usePageTab";
import { useWorkspaceContext } from "../../hooks/useWorkspaceContext";
import { useWorkspacePermissions } from "../../hooks/useWorkspacePermissions";
import { useErrorMessage } from "../../hooks/useErrorMessage";
import { emptyDraft, byId, effectiveActions, effectiveProperties, mappingFor, upsert } from "../../lib/coreModel";
import { branchProblem } from "../../lib/derivedEditing";
import { ONTOLOGY_SAVED, notifyOntologySaved, type OntologySaved, type ElementRequest, type ElementTab } from "../../lib/elementInspector";
import {
  CATALOG_TAB_LABELS,
  ELEMENT_INSPECTOR_KINDS,
  INSPECTABLE_KINDS,
  INSPECTABLE_NOUN,
  type InspectableKind,
  type ResourceCatalogTab,
} from "../../lib/elementKinds";
import { countElementChanges } from "../../lib/elementDiff";
import { useElementDetail } from "../../hooks/useElementDetail";
import { relationsFor, rulesFor, type PanelProps } from "../../lib/elementModel";
import { preservePropertyBindings, type PropertyBindingEdits } from "../../lib/propertyBindingEditing";
import { newId } from "../../lib/id";
import { documentDisplayText } from "../../lib/instanceDisplay";
import { metricErrors, newMetric, storedMetric } from "../../lib/metricEditing";
import { objectMapping, shortObjectName } from "../../lib/objectMapping";
import { newDataset } from "../../lib/datasetEditing";
import { ContentBlock, ContentBlockScope, PageBody, PageHeader, PageTabs, Panel, PanelToolbar, SectionTitle } from "../layout";
import { KIND } from "../proposals/elementMeta";
import { ActionDefinitionTag, ActionReadOnlyPanel, ObjectActionsPanel } from "./ActionPanel";
import { DatasetPanel } from "./DatasetPanel";
import { StatusPill } from "./ElementFormParts";
import { ElementInstances } from "./ElementInstances";
import { ObjectBasicPanel, RulesPanel } from "./ElementPanels";
import { joinProblem } from "../../lib/objectMappingEditing";
import { LinkOverviewPanel } from "./LinkOverviewPanel";
import { LinkDetailsPanel } from "./LinkDetailsPanel";
import { MetricPanel } from "./MetricPanel";
import { PropertiesPanel } from "./PropertyMappingTable";
import { RelationsPanel } from "./RelationMappingTable";

const { Text } = Typography;

type InspectKind = InspectableKind;
type EditableInspectKind = Exclude<InspectKind, "action">;
type Element = ObjectType | LinkType | Metric | Dataset | Action;
type Loaded = { draft: Draft; session: ModelingSession | null; versionId: string | null; complete: boolean };
type Resolved = { kind: InspectKind; element: Element | undefined; tab?: ElementTab; factId?: string };
type ImpactPreview = {
  sessionId: string;
  candidate: SessionElementSavePreview;
  signature: string;
  items: SessionElementSaveImpact["affected_items"];
};

const KINDS: Set<string> = ELEMENT_INSPECTOR_KINDS;
const NEW_KINDS: readonly EditableInspectKind[] = INSPECTABLE_KINDS.filter((k): k is EditableInspectKind => k !== "action");
const NOUN = INSPECTABLE_NOUN;
const CATALOG_TAB_BY_KIND: Record<InspectKind, ResourceCatalogTab> = {
  object_type: "entities",
  link_type: "relations",
  metric: "metrics",
  dataset: "datasets",
  action: "actions",
};

/** Opens the owning resource for a nested element (property, rule, mapping, fact). */
function resolve(draft: Draft, kind: string, id: string): Resolved {
  switch (kind) {
    case "object_type":
    case "link_type":
    case "metric":
    case "dataset":
    case "action":
      return { kind, element: byId((draft[COLLECTION_BY_KIND[kind]] ?? []) as Element[], id) };
    case "property":
      return {
        kind: "object_type",
        element: byId(draft.object_types, byId(draft.properties, id)?.owner_type_id),
        tab: "properties",
      };
    case "mapping":
      return {
        kind: "object_type",
        element: byId(draft.object_types, byId(draft.mappings, id)?.type_id),
        tab: "properties",
      };
    case "material_object": {
      const fact = byId(draft.material_objects, id);
      return { kind: "object_type", element: byId(draft.object_types, fact?.type_id), tab: "instances", factId: fact?.id };
    }
    case "material_link":
      return {
        kind: "link_type",
        element: byId(draft.link_types, byId(draft.material_links, id)?.type_id),
        tab: "instances",
      };
    case "rule": {
      const rule = byId(draft.rules, id);
      if (!rule) return { kind: "object_type", element: undefined };
      const owner = rule.owner_kind === "property" ? byId(draft.properties, rule.owner_id)?.owner_type_id : rule.owner_id;
      return rule.owner_kind === "link_type"
        ? { kind: "link_type", element: byId(draft.link_types, owner), tab: "rules" }
        : { kind: "object_type", element: byId(draft.object_types, owner), tab: "rules" };
    }
    default:
      return { kind: "object_type", element: undefined };
  }
}

function blank(draft: Draft, kind: EditableInspectKind, id: string, owner: string | null): Element {
  const base = { id, display_name: "", name: "", description: "", synonyms: [], evidence: [] };
  if (kind === "object_type")
    return { ...base, tags: [], extends: null, derived_by: [], title_property_id: null };
  if (kind === "link_type") {
    const source = byId(draft.object_types, owner)?.id ?? draft.object_types[0]?.id ?? "";
    return {
      id, display_name: "", name: "", description: "", synonyms: [], evidence: [],
      verbalizes: [], tags: [],
      source_type_id: source,
      target_type_id: draft.object_types.find((o) => o.id !== source)?.id ?? source,
      multiplicity: "many_to_one",
      source_role_name: null,
      target_role_name: null,
      data_join: null,
    };
  }
  if (kind === "metric") return newMetric(id, byId(draft.datasets, owner)?.id ?? draft.datasets[0]?.id ?? null);
  return newDataset(id);
}

/** First problem to fix before saving, or null. */
function saveProblem(draft: Draft, kind: EditableInspectKind, element: Element): string | null {
  if (kind === "dataset") {
    const dataset = element as Dataset;
    if (!dataset.name.trim()) return "请填写数据集名称";
    if (dataset.snapshot_date_column === "") return "请选择快照日期字段";
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(dataset.name)) return "英文标识只能使用 ASCII 字母、数字和下划线";
    if (!dataset.connection_id) return "请选择数据连接";
    return dataset.source_kind === "query" ? dataset.query_sql && dataset.columns ? null : "请在字段页填写 SQL 并校验探测列" : dataset.table_name ? null : "请填写表或视图";
  }
  if (kind === "metric") return Object.values(metricErrors(draft, element as Metric))[0] ?? null;
  const named = element as ObjectType | LinkType;
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(named.name)) return `请填写${NOUN[kind]}的有效英文标识`;
  if (rulesFor(draft, named).some((r) => !/^[A-Za-z_][A-Za-z0-9_]*$/.test(r.name) || !r.expression.trim()))
    return "有规则还没有填写有效英文标识和表达式";
  if (kind === "link_type") {
    const relation = element as LinkType;
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(relation.name)) return "关系标识只能使用字母、数字和下划线，且不能以数字开头";
    if ((relation.verbalizes ?? []).some((reading) => {
      const tokens = [...reading.matchAll(/\{([^{}]+)\}/g)].map((match) => match[1]);
      return !tokens.includes("source") || !tokens.includes("target") || tokens.some((token) => token !== "source" && token !== "target") || /[{}]/.test(reading.replace(/\{(?:source|target)\}/g, ""));
    })) return "关系含义必须保留 {来源} 和 {目标} 两端占位符";
    return joinProblem(relation.data_join);
  }
  const object = element as ObjectType;
  const unnamed = draft.properties.find((p) => p.owner_type_id === object.id && !(/^[A-Za-z_][A-Za-z0-9_]*$/.test(p.name)));
  if (unnamed) return "有属性还没有填写有效英文标识";
  const derived = branchProblem(draft, object.derived_by);
  if (derived) return derived;
  for (const join of Object.values(mappingFor(draft, object.id)?.inherited_link_bindings ?? {})) {
    const problem = joinProblem(join);
    if (problem) return problem;
  }
  return null;
}

function affectedElementName(
  draft: Draft,
  base: Draft,
  item: Pick<AffectedItem, "target_kind" | "target_id">,
): string {
  const { target_kind: kind, target_id: id } = item;
  switch (kind) {
    case "object_type":
    case "property":
    case "link_type":
    case "rule":
    case "metric":
    case "dataset":
    case "value_type":
    case "action": {
      const collection = COLLECTION_BY_KIND[kind];
      const found =
        byId((draft[collection] ?? []) as { id: string; name?: string; display_name?: string | null }[], id) ??
        byId((base[collection] ?? []) as { id: string; name?: string; display_name?: string | null }[], id);
      return (found?.display_name || found?.name)?.trim() || id;
    }
    case "mapping": {
      const mapping = byId(draft.mappings, id) ?? byId(base.mappings, id);
      const owner = mapping
        ? (byId(draft.object_types, mapping.type_id) ?? byId(base.object_types, mapping.type_id))
        : undefined;
      return (owner?.display_name || owner?.name)?.trim() || id;
    }
    case "material_object": {
      const baseFact = byId(base.material_objects, id);
      if (baseFact) return documentDisplayText(base, baseFact);
      const fact = byId(draft.material_objects, id);
      return fact ? documentDisplayText(draft, fact) : id;
    }
    case "material_link": {
      const link = byId(base.material_links, id) ?? byId(draft.material_links, id);
      if (!link) return id;
      const src = byId(base.material_objects, link.source_id) ?? byId(draft.material_objects, link.source_id);
      const tgt = byId(base.material_objects, link.target_id) ?? byId(draft.material_objects, link.target_id);
      const srcText = src ? documentDisplayText(base, src) : link.source_id;
      const tgtText = tgt ? documentDisplayText(base, tgt) : link.target_id;
      return `${srcText} → ${tgtText}`;
    }
  }
}

function errorText(e: unknown): ReactNode {
  if (e instanceof ApiError) {
    const details = e.errors.map((issue) => issue.message).filter(Boolean);
    const head = e.status === 409 ? `${e.message}。你的修改仍保留，可以取消编辑后重新读取。` : e.message;
    return details.length ? (
      <div className="flex flex-col gap-1">
        <span>{head}</span>
        <ul className="m-0 pl-5">
          {details.slice(0, 8).map((d, i) => (
            <li key={i}>{d}</li>
          ))}
        </ul>
      </div>
    ) : (
      head
    );
  }
  return e instanceof Error ? e.message : "保存失败";
}

/** The semantic graph's in-place view of one element; every other entry opens its page. */
export function ElementModal({
  request,
  onChange,
  onClose,
}: {
  request: ElementRequest;
  onChange: (request: ElementRequest) => void;
  onClose: () => void;
}) {
  const sessionId = request.sessionId ?? null;
  return (
    <ElementView
      key={`${request.kind}:${request.id}:${sessionId}:${request.previewHash}`}
      variant="modal"
      versionId={request.versionId ?? null}
      kind={request.kind}
      id={request.id}
      sessionId={sessionId}
      previewHash={request.previewHash ?? null}
      owner={request.owner ?? null}
      startEditing={request.mode === "edit"}
      tab={request.tab ?? null}
      onTab={(tab) => onChange({ ...request, tab })}
      onCreated={(next) => onChange({ ...request, ...next, mode: undefined })}
      onClose={onClose}
    />
  );
}

type ViewProps = {
  variant: "modal" | "page";
  versionId?: string | null;
  kind: string;
  id: string;
  sessionId: string | null;
  previewHash: string | null;
  owner: string | null;
  startEditing: boolean;
  tab: string | null;
  onTab: (tab: ElementTab) => void;
  /** A new element was saved under this id. */
  onCreated: (request: ElementRequest) => void;
  onClose: () => void;
};

export function ElementView({
  variant,
  versionId: requestedVersionId,
  kind: requestedKind,
  id,
  sessionId,
  previewHash,
  owner,
  startEditing,
  tab: requestedTabKey,
  onTab,
  onCreated,
  onClose,
}: ViewProps) {
  const { workspace, refresh } = useWorkspaceContext();
  const { canRead, canEdit } = useWorkspacePermissions();
  const detail = useElementDetail();
  const active = usePageActive();
  const page = useContext(PageTabContext);
  const modal = variant === "modal";
  // A page owns its tab's unsaved state; a modal reports on top of the page beneath it.
  const reportElement = modal ? page?.updateElement : page?.update;
  const body = useRef<HTMLDivElement>(null);
  const creating = id === "new";
  const createdId = useRef(newId());
  const effectiveId = creating ? createdId.current : id;
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const draftRef = useRef<Draft | null>(null);
  const propertyBindings = useRef<PropertyBindingEdits>(new Map());
  draftRef.current = draft;
  const isActionRequest = requestedKind === "action";
  const [editing, setEditing] = useState(
    !previewHash && !isActionRequest && (creating || startEditing) && canEdit,
  );
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const editRead = useRef({ revision: 0, pending: false });
  useEffect(() => {
    editRead.current.revision++;
    if (editRead.current.pending) { editRead.current.pending = false; setBusy(false); }
    return () => { editRead.current.revision++; };
  }, [active, workspace.id, requestedKind, id, requestedVersionId]);
  const [error, setError] = useState<ReactNode>(null);
  useErrorMessage(draft ? error : null);
  const [showErrors, setShowErrors] = useState(false);
  const [impactPreview, setImpactPreview] = useState<ImpactPreview | null>(null);
  const [notice, setNotice] = useState("");
  const [writeIssues, setWriteIssues] = useState<DraftIssue[]>([]);
  const [expanded, setExpanded] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [versionChanged, setVersionChanged] = useState(false);
  const pendingSave = useRef<{
    candidateSignature: string;
    fullSignature: string;
    sessionId: string;
    payload: SessionElementSave;
  } | null>(null);
  const hasSession = Boolean(sessionId || loaded?.session);
  useEffect(() => {
    const published = (event: Event) => {
      const detailEvent = (event as CustomEvent<OntologySaved>).detail;
      if (!hasSession && !busy && detailEvent.workspaceId === workspace.id && detailEvent.session === null) {
        setVersionChanged(true);
      }
    };
    window.addEventListener(ONTOLOGY_SAVED, published);
    return () => window.removeEventListener(ONTOLOGY_SAVED, published);
  }, [workspace.id, hasSession, busy]);
  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(""), 2200);
    return () => window.clearTimeout(timer);
  }, [notice]);
  useEffect(() => {
    let live = true;
    setError(null);
    setVersionChanged(false);
    const load = async () => {
      if (!KINDS.has(requestedKind)) throw new Error("不支持的元素类型");
      if (sessionId && !canRead) throw new Error("没有权限查看此内容");
      const current = await api.workspace(workspace.id);
      let source: Loaded;
      if (sessionId) {
        const session = await modelingApi.get(workspace.id, sessionId);
        if (previewHash) {
          const preview = await publishApi.preview(session);
          if (preview.merged_snapshot_sha256 !== previewHash)
            throw new Error("待发布内容已变化，请关闭弹窗并重新预览");
          source = { draft: { ...preview.merged_model, material_objects: session.draft.material_objects, material_links: session.draft.material_links }, session: null, versionId: preview.current_version_id, complete: true };
        } else source = { draft: session.draft, session, versionId: current.version_id, complete: true };
      } else if ((creating || startEditing) && canEdit && !isActionRequest) {
        const session = await modelingApi.personal(workspace.id);
        source = { draft: session.draft, session, versionId: current.version_id, complete: true };
      } else {
        const fixed = requestedVersionId ?? current.version_id;
        if (!fixed && !creating) throw new Error("还没有发布内容");
        const complete = creating || startEditing || requestedKind === "material_object" || requestedKind === "material_link";
        const model = !fixed ? emptyDraft(workspace.id) : complete
          ? canRead ? await modelingApi.snapshot(workspace.id, fixed) : (await api.presentation(workspace.id, fixed)).model
          : { ...(await api.elementPresentation(workspace.id, requestedKind as TargetKind, id, fixed)).model, material_objects: [], material_links: [] };
        source = { draft: model, session: null, versionId: fixed, complete };

      }
      let value = (startEditing || creating) && !isActionRequest ? structuredClone(source.draft) : source.draft;
      if (creating) {
        if (!canEdit) throw new Error("没有权限新建");
        if (isActionRequest) throw new Error("动作定义暂不支持手工新建，请通过建模对话提案或导入");
        if (!NEW_KINDS.includes(requestedKind as EditableInspectKind)) throw new Error("请从所属对象或关系中新增");
        const kind = requestedKind as EditableInspectKind;
        value = upsert(value, COLLECTION_BY_KIND[kind], blank(value, kind, effectiveId, owner) as never);
      }
      if (live) {
        pendingSave.current = null;
        propertyBindings.current.clear();
        draftRef.current = value;
        setLoaded(source);
        setDraft(value);
      }
    };
    void load().catch((e: Error) => live && setError(e.message));
    return () => {
      live = false;
    };
  }, [workspace.id, canRead, canEdit, requestedKind, isActionRequest, creating, effectiveId, sessionId, previewHash, owner, attempt, requestedVersionId]);
  useEffect(() => {
    if (!modal || (!dirty && !busy)) return;
    const warn = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [modal, dirty, busy]);

  const resolved = draft ? resolve(draft, requestedKind, effectiveId) : null;
  const kind: InspectKind = resolved?.kind ?? (INSPECTABLE_KINDS.includes(requestedKind as InspectKind) ? (requestedKind as InspectKind) : "object_type");
  const element = resolved?.element;
  const object = kind === "object_type" ? (element as ObjectType | undefined) : undefined;
  const link = kind === "link_type" ? (element as LinkType | undefined) : undefined;
  const properties = draft && object ? effectiveProperties(draft, object.id) : [];
  const relations = draft && object ? relationsFor(draft, object) : [];
  const rules = draft && (object || link) ? rulesFor(draft, (object ?? link)!) : [];
  const objectActions = draft && object ? effectiveActions(draft, object.id) : [];
  const member = canRead;
  const tabs: { key: ElementTab; label: string; count?: number }[] = object
    ? [
        { key: "basic", label: "概览" },
        { key: "properties", label: "字段", count: properties.length },
        { key: "relations", label: "关系", count: relations.length },
        { key: "rules", label: "规则", count: rules.length },
        { key: "actions", label: "动作", count: objectActions.length },
      ]
    : link
      ? [
          { key: "basic", label: "概览" },
          ...(member ? [{ key: "mapping" as const, label: "映射" }] : []),
          { key: "rules", label: "规则", count: rules.length },
        ]
      : kind === "dataset" ? [
          { key: "basic", label: "概览" }, { key: "fields", label: "字段" },
        ] : [];
  const requestedTab = requestedTabKey ?? resolved?.tab ?? "basic";
  const compatible =
    object && requestedTab === "instances"
      ? "properties"
      : kind === "dataset" && ["source", "columns", "preview"].includes(requestedTab)
      ? "fields"
      : kind === "dataset" && requestedTab === "references"
      ? "basic"
      : link && ["definition", "instances"].includes(requestedTab)
      ? "basic"
      : link && requestedTab === "data"
      ? "mapping"
      : requestedTab === "data" || (requestedTab === "mapping" && object)
      ? "properties"
      : requestedTab === "overview" || requestedTab === "endpoints"
        ? "basic"
        : requestedTab;
  const selectedTab = tabs.find((t) => t.key === compatible)?.key ?? "basic";
  const selectTab = onTab;
  useEffect(() => {
    if (!loaded || !body.current) return;
    if (kind === "object_type" && requestedTab === "instances") {
      body.current.querySelector<HTMLElement>("[data-element-instances]")?.scrollIntoView?.({ block: "start" });
      return;
    }
    if (kind === "dataset" && ["source", "columns", "preview", "references"].includes(requestedTab)) {
      body.current.querySelector<HTMLElement>(`[data-dataset-section="${requestedTab}"]`)?.scrollIntoView?.({ block: "start" });
      return;
    }
    Array.from(body.current.querySelectorAll<HTMLElement>("[data-element-id]"))
      .find((el) => el.dataset.elementId === id)
      ?.scrollIntoView?.({ block: "nearest" });
  }, [loaded, selectedTab, id, kind, requestedTab]);

  const discard = () => {
    pendingSave.current = null;
    propertyBindings.current.clear();
    const nextDraft = loaded?.draft ?? null;
    draftRef.current = nextDraft;
    flushSync(() => {
      setDirty(false);
      setEditing(false);
      setError(null);
      setShowErrors(false);
      setImpactPreview(null);
      setWriteIssues([]);
      setDraft(nextDraft);
    });
    reportElement?.({ dirty: false, busy: false });
  };
  const close = () => {
    if (busy) return;
    discard();
    onClose();
  };
  // References always lead to a detail page; a page keeps its own edits meanwhile.
  const openPage = (request: ElementRequest) => {
    if (modal) close();
    const activeSessionId = loaded?.session?.id ?? sessionId;
    detail.open({
      ...request,
      sessionId: activeSessionId,
      previewHash: previewHash ?? undefined,
      versionId: activeSessionId ? undefined : (loaded?.versionId ?? undefined),
    });
  };
  const open = (request: ElementRequest) => {
    if (busy) return;
    if (element && request.id === element.id && request.kind === kind && request.mode !== "edit") {
      selectTab(request.tab ?? "basic");
      return;
    }
    openPage(request);
  };
  const buildCandidate = (
    sourceDraft: Draft | null = draftRef.current,
  ): { sessionId: string; candidate: SessionElementSavePreview; problem: string | null; signature: string } | null => {
    if (!sourceDraft || !loaded?.complete || !loaded.session || !member || previewHash) return null;
    const currentResolved = resolve(sourceDraft, requestedKind, effectiveId);
    const currentKind: InspectKind =
      currentResolved?.kind ??
      (INSPECTABLE_KINDS.includes(requestedKind as InspectKind) ? (requestedKind as InspectKind) : "object_type");
    const currentElement = currentResolved?.element;
    if (!currentElement || currentKind === "action") return null;
    const value =
      currentKind === "metric"
        ? upsert(sourceDraft, "metrics", storedMetric(currentElement as Metric))
        : sourceDraft;
    const candidate: SessionElementSavePreview = {
      target_kind: currentKind,
      target_id: currentElement.id,
      expected_session_revision: loaded.session.revision,
      draft: value,
    };
    return {
      sessionId: loaded.session.id,
      problem: saveProblem(value, currentKind, currentElement),
      signature: JSON.stringify(candidate),
      candidate,
    };
  };
  const sendSaveRequest = async (
    targetSessionId: string,
    requestPayload: SessionElementSave,
    candidateSignature: string,
    fullSignature: string,
  ) => {
    pendingSave.current = {
      candidateSignature,
      fullSignature,
      sessionId: targetSessionId,
      payload: requestPayload,
    };
    let result: ModelingSession;
    try {
      result = await modelingApi.saveElement(workspace.id, targetSessionId, requestPayload);
    } catch (e) {
      if (e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 408 && e.status !== 429) {
        pendingSave.current = null;
      }
      throw e;
    }
    pendingSave.current = null;
    const next: Loaded = {
      draft: result.draft,
      session: result,
      versionId: loaded?.versionId ?? result.base_version_id,
      complete: true,
    };
    draftRef.current = next.draft;
    flushSync(() => {
      setLoaded(next);
      propertyBindings.current.clear();
      setDraft(next.draft);
      setImpactPreview(null);
      setDirty(false);
      setEditing(false);
      setShowErrors(false);
      setWriteIssues(result.write_issues ?? []);
      setBusy(false);
    });
    reportElement?.({ dirty: false, busy: false });
    notifyOntologySaved({ workspaceId: workspace.id, session: result });
    refresh();
    setNotice("已保存到草稿");
    if (creating || (variant === "page" && !sessionId)) {
      onCreated({ kind, id: requestPayload.target_id, tab: selectedTab, sessionId: result.id });
    }
  };
  const performSave = async (
    targetSessionId: string,
    payload: SessionElementSavePreview,
    candidateSignature: string,
    affectedItems?: AffectedItem[],
  ) => {
    const savePayload = affectedItems ? { ...payload, affected_items: affectedItems } : payload;
    const fullSignature = JSON.stringify({ sessionId: targetSessionId, ...savePayload });
    const key =
      pendingSave.current?.fullSignature === fullSignature
        ? pendingSave.current.payload.idempotency_key
        : newId();
    await sendSaveRequest(targetSessionId, { ...savePayload, idempotency_key: key }, candidateSignature, fullSignature);
  };
  const runPreviewAndSave = async () => {
    let current = buildCandidate();
    if (!current) return;
    if (current.problem) {
      setShowErrors(true);
      setError(current.problem);
      return;
    }
    setBusy(true);
    setError(null);
    setNotice("");
    try {
      // Retry an unacknowledged save directly so a lost response still hits the server's idempotency receipt.
      if (
        pendingSave.current &&
        pendingSave.current.candidateSignature === current.signature &&
        pendingSave.current.sessionId === current.sessionId
      ) {
        const pending = pendingSave.current;
        await sendSaveRequest(pending.sessionId, pending.payload, pending.candidateSignature, pending.fullSignature);
        return;
      }
      while (current) {
        const requestSignature = current.signature;
        const impact = await modelingApi.previewElementSave(workspace.id, current.sessionId, current.candidate);
        const latest = buildCandidate();
        if (!latest) return;
        if (latest.problem) {
          setImpactPreview(null);
          setShowErrors(true);
          setError(latest.problem);
          return;
        }
        if (latest.signature !== requestSignature) {
          current = latest;
          continue;
        }
        if (impact.affected_items.length > 0) {
          setImpactPreview({
            sessionId: latest.sessionId,
            candidate: latest.candidate,
            signature: latest.signature,
            items: impact.affected_items,
          });
          return;
        }
        await performSave(latest.sessionId, latest.candidate, latest.signature);
        return;
      }
    } catch (e) {
      setImpactPreview(null);
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };
  const save = async () => {
    if (busy) return;
    await runPreviewAndSave();
  };
  const confirmSave = async () => {
    if (!impactPreview || busy) return;
    const built = buildCandidate();
    if (!built) return;
    if (built.problem) {
      setImpactPreview(null);
      setShowErrors(true);
      setError(built.problem);
      return;
    }
    if (built.signature !== impactPreview.signature) {
      setImpactPreview(null);
      await runPreviewAndSave();
      return;
    }
    const affected_items: AffectedItem[] = impactPreview.items.map(
      ({ target_kind, target_id, expected_target_hash }) => ({
        target_kind,
        target_id,
        expected_target_hash,
      }),
    );
    setBusy(true);
    setError(null);
    setNotice("");
    try {
      setImpactPreview(null);
      await performSave(built.sessionId, built.candidate, built.signature, affected_items);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };
  const beginEdit = async () => {
    if (!loaded || !draft || !member || previewHash || busy) return;
    const revision = editRead.current.revision;
    editRead.current.pending = true;
    setBusy(true);
    try {
      let session = loaded.session;
      let baseline = loaded.draft;
      if (!session) {
        session = await modelingApi.personal(workspace.id);
        if (revision !== editRead.current.revision) return;
        baseline = session.draft;
      } else if (!loaded.complete) {
        baseline = await modelingApi.snapshot(workspace.id, loaded.versionId);
        if (revision !== editRead.current.revision) return;
      }
      const copy = structuredClone(baseline);
      setLoaded({ ...loaded, draft: baseline, session, complete: true });
      draftRef.current = copy;
      setDraft(copy);
      setEditing(true);
      setNotice("");
      setWriteIssues([]);
    } catch (problem) { if (revision === editRead.current.revision) setError(errorText(problem)); }
    finally { if (revision === editRead.current.revision) { editRead.current.pending = false; setBusy(false); } }
  };
  const cancel = () => {
    if (creating) {
      flushSync(() => {
        setDirty(false);
        setEditing(false);
      });
      reportElement?.({ dirty: false, busy: false });
      close();
    } else {
      discard();
      setAttempt((n) => n + 1);
    }
  };
  const change = (next: Draft) => {
    if (draftRef.current) next = preservePropertyBindings(draftRef.current, next, propertyBindings.current);
    draftRef.current = next;
    pendingSave.current = null;
    setDraft(next);
    setDirty(true);
    setNotice("");
    setWriteIssues([]);
    setImpactPreview(null);
  };
  const activeSessionId = previewHash ? null : (loaded?.session?.id ?? sessionId);
  const baseDraft = loaded?.draft ?? null;
  const unsavedCount = useMemo(() => {
    if (!editing || !draft || !element) return 0;
    const diffCount = countElementChanges(baseDraft, draft, kind, element.id);
    if (diffCount > 0) return diffCount;
    return dirty || creating ? 1 : 0;
  }, [editing, baseDraft, draft, kind, element, dirty, creating]);
  const saveRef = useRef(save);
  saveRef.current = save;
  useEffect(() => {
    if (!active || !editing || busy || impactPreview || !element || (!dirty && !creating)) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        void saveRef.current();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [active, editing, busy, impactPreview, element, dirty, creating]);
  const panel: PanelProps | null =
    draft && (object || link)
      ? { draft, baseDraft, type: (object ?? link)!, editing, canEdit: canEdit && !previewHash, sessionId: activeSessionId, versionId: loaded?.versionId ?? undefined, partialRead: loaded?.complete === false, change, open }
      : null;
  const Icon = { object_type: Box, link_type: GitBranch, metric: Sigma, dataset: Database, action: Zap }[kind];
  const record = draft && object ? objectMapping(draft, object) : null;
  const title = displayName(element)
    ? kind === "object_type" || kind === "link_type"
      ? shortObjectName(element!)
      : displayName(element)
    : creating
      ? `新建${NOUN[kind]}`
      : NOUN[kind];
  // Without a display name the title already is the identifier; show it once.
  const technical = element && "display_name" in element && element.display_name ? element.name : "";
  const readScope = JSON.stringify([workspace.id, kind, element?.id, loaded?.versionId, activeSessionId, loaded?.session?.revision, previewHash]);
  const contentFor = (tab: ElementTab) => {
    const panelActive = active && tab === selectedTab;
    if (!draft || !element) return null;
    if (kind === "metric")
      return (
        <MetricPanel
          key={readScope}
          active={panelActive}
          draft={draft}
          baseDraft={baseDraft}
          metric={element as Metric}
          editing={editing}
          canPreview={member && !previewHash}
          showErrors={showErrors}
          context={
            loaded?.session
              ? { session_id: loaded.session.id, expected_session_revision: loaded.session.revision }
              : { expected_current_version_id: loaded?.versionId ?? null }
          }
          change={change}
          open={open}
        />
      );
    if (kind === "action")
      return <ActionReadOnlyPanel draft={draft} action={element as Action} open={open} />;
    if (kind === "dataset")
      return <DatasetPanel key={readScope} active={panelActive} draft={draft} baseDraft={baseDraft} dataset={element as Dataset} editing={editing} change={change} open={open} tab={tab} canPreview={member} revision={loaded?.session?.revision} />;
    if (!panel) return null;
    if (object) {
      const props = panel as PanelProps<ObjectType>;
      if (tab === "properties") return <div className="flex min-w-0 flex-col gap-4">
        <PropertiesPanel key={`${object.id}:${requestedKind === "property" ? id : "all"}`} {...props} initialPropertyId={requestedKind === "property" ? id : undefined} />
        {member && !creating && <ContentBlock aria-label="实体实例" data-element-instances="">
          <SectionTitle title="实例" />
          <ElementInstances key={`${object.id}:${editing ? "edit" : "read"}`} {...panel} active={panelActive} readScope={readScope} canBrowseDatabase={!previewHash && !editing} initialObjectId={resolved?.factId} />
        </ContentBlock>}
      </div>;
      if (tab === "relations") return <RelationsPanel key={`${object.id}:${editing ? "edit" : "read"}`} {...props} />;
      if (tab === "rules") return <RulesPanel key={`${object.id}:${requestedKind === "rule" ? id : "all"}`} {...panel} initialRuleId={requestedKind === "rule" ? id : undefined} />;
      if (tab === "actions") return <ObjectActionsPanel key={object.id} draft={draft} type={object} open={open} />;
      return <ObjectBasicPanel {...props} />;
    }
    if (tab === "rules") return <RulesPanel key={`${link?.id}:${requestedKind === "rule" ? id : "all"}`} {...panel} initialRuleId={requestedKind === "rule" ? id : undefined} />;
    if (tab === "mapping") return <LinkDetailsPanel {...(panel as PanelProps<LinkType>)} showBinding={member} />;
    return <LinkOverviewPanel
      {...(panel as PanelProps<LinkType>)}
      active={panelActive}
      showInstances={member && !creating}
      initialInstances={requestedTab === "instances"}
      canBrowseDatabase={!previewHash && !editing}
    />;
  };
  // Visited tabs stay mounted and are only hidden. Remounting a tab's tables
  // re-measures them (rc-table forces a full-page layout on mount), which over
  // a large ontology view cost about a second per switch.
  const [visited, setVisited] = useState<ElementTab[]>([]);
  const elementKey = JSON.stringify([workspace.id, kind, element?.id, loaded?.versionId, sessionId, previewHash]);
  useEffect(() => setVisited([]), [elementKey]);
  useEffect(() => {
    if (tabs.length && !visited.includes(selectedTab)) setVisited((current) => [...current, selectedTab]);
  }, [selectedTab, tabs.length, visited]);
  const content = !tabs.length || kind === "dataset"
    ? contentFor(selectedTab)
    : (visited.includes(selectedTab) ? visited : [...visited, selectedTab]).map((tab) => (
        <div key={`${elementKey}:${tab}`} hidden={tab !== selectedTab} className="min-w-0">{contentFor(tab)}</div>
      ));
  useLayoutEffect(() => {
    reportElement?.(modal ? { dirty, busy } : { title: displayName(element) || title, dirty, busy });
    return () => reportElement?.({ dirty: false, busy: false });
  }, [modal, title, element, dirty, busy, reportElement]);
  const statusPill = record && (
    record.mode === "virtual" ? (
      <StatusPill tone="neutral">虚拟父对象</StatusPill>
    ) : record.mode === "unbound" ? (
      <StatusPill tone="neutral">未绑定数据集</StatusPill>
    ) : record.state === "partial" ? (
      <StatusPill tone="warning">部分映射 {record.covered}/{record.total}</StatusPill>
    ) : record.state === "mapped" ? (
      <StatusPill tone="success">已映射</StatusPill>
    ) : (
      <StatusPill tone="neutral">{record.label}</StatusPill>
    )
  );
  const control = modal ? "small" : "middle";
  const refreshPublished = async () => {
    if (editing || busy) return;
    setBusy(true);
    try {
      const current = await api.workspace(workspace.id);
      if (!current.version_id) throw new Error("还没有发布内容");
      onCreated({ kind: requestedKind as TargetKind, id, tab: selectedTab, sessionId: null, versionId: current.version_id });
      setAttempt(value => value + 1);
      refresh();
    } catch (problem) { setError(errorText(problem)); }
    finally { setBusy(false); }
  };
  const actions = (
    <>
      {versionChanged && <Button size={control} disabled={editing || busy} onClick={() => void refreshPublished()}>版本已更新，刷新</Button>}
      {editing && unsavedCount > 0 && (
        <StatusPill tone="warning" dot className="font-semibold">
          {unsavedCount} 处未保存修改
        </StatusPill>
      )}
      {notice && (
        <StatusPill tone="success" role="status" className="font-semibold">
          ✓ {notice}
        </StatusPill>
      )}
      {!editing && canEdit && kind !== "action" && !previewHash && element && (
        <Button size={control} icon={<Pencil className="size-icon-sm" />} onClick={() => void beginEdit()} disabled={!loaded || busy}>
          编辑
        </Button>
      )}
      {editing && (
        <>
          <Button size={control} disabled={busy} onClick={cancel}>取消</Button>
          <Tooltip title="保存修改 (⌘S)">
            <Button
              size={control}
              type="primary"
              icon={<Save className="size-icon-sm" />}
              loading={busy}
              disabled={!element || (!dirty && !creating)}
              onClick={() => void save()}
            >
              保存
            </Button>
          </Tooltip>
        </>
      )}
      {modal && element && !creating && (
        <Button size="small" disabled={busy} onClick={() => openPage({ kind, id: element.id, tab: selectedTab })}>
          打开详情
        </Button>
      )}
      {modal && (
        <Tooltip title={expanded ? "还原弹窗" : "展开弹窗"}>
          <Button
            size="small"
            type="text"
            disabled={busy}
            aria-label={expanded ? "还原弹窗" : "展开弹窗"}
            icon={expanded ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
            onClick={() => setExpanded(!expanded)}
          />
        </Tooltip>
      )}
    </>
  );
  const tabItems = tabs.map((tab) => ({
    key: tab.key,
    disabled: busy,
    label: (
      <span>
        {tab.label}
        {tab.count !== undefined && <span className="ml-1 tabular-nums text-xs text-muted">{tab.count}</span>}
      </span>
    ),
  }));
  const separateBlocks = !modal && (
    kind === "object_type" || kind === "link_type" ||
    kind === "metric" || kind === "dataset" || kind === "action"
  );
  const main = (
    <div ref={body} aria-busy={busy} className="element-detail-body flex min-h-0 flex-1 flex-col">
      {modal && tabs.length > 0 && (
        <PanelToolbar className="shrink-0">
          <Tabs
            activeKey={selectedTab}
            onChange={(key) => !busy && selectTab(key as ElementTab)}
            items={tabItems}
          />
        </PanelToolbar>
      )}
      <div className={`flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto ${separateBlocks ? "" : "p-4"}`}>
        {error && (
          <Alert
            type="error"
            showIcon
            title={error}
            action={
              !draft ? (
                <Button size="small" onClick={() => setAttempt((n) => n + 1)}>
                  重新读取
                </Button>
              ) : undefined
            }
          />
        )}
        {writeIssues.length > 0 && (
          <Alert
            type="warning"
            showIcon
            closable={{ onClose: () => setWriteIssues([]) }}
            title={`已保存到草稿，以下 ${writeIssues.length} 项在发布前仍需完善`}
            description={
              <ul className="m-0 pl-5 text-xs">
                {writeIssues.map((issue, idx) => (
                  <li key={`${issue.code}:${issue.target_id ?? idx}`}>{issue.message}</li>
                ))}
              </ul>
            }
          />
        )}
        {!loaded && !error && (
          <div className="flex justify-center py-12" role="status" aria-label="正在读取">
            <Spin />
          </div>
        )}
        {loaded && !element && <Text type="secondary">此元素不存在，或已从当前内容中删除。</Text>}
        {content && (
          <ConfigProvider componentDisabled={busy}>
            <fieldset disabled={busy} className="m-0 min-w-0 border-0 p-0">
              <ContentBlockScope separate={separateBlocks}>{content}</ContentBlockScope>
            </fieldset>
          </ConfigProvider>
        )}
      </div>
    </div>
  );
  const impact = impactPreview && draft && (
    <Modal
      open
      title="确认保存影响"
      okText="确认保存"
      cancelText="取消"
      okButtonProps={{ loading: busy }}
      cancelButtonProps={{ disabled: busy }}
      onOk={() => void confirmSave()}
      onCancel={() => !busy && setImpactPreview(null)}
      destroyOnHidden
    >
      <div className="flex flex-col gap-3">
        <Text type="secondary">确认后这些元素会随本次保存一并改写</Text>
        <ul className="m-0 list-none divide-y divide-rule-soft p-0">
          {impactPreview.items.map((item) => (
            <li key={`${item.target_kind}:${item.target_id}`} className="py-2">
              <div className="flex flex-col gap-1">
                <span className="flex flex-wrap items-center gap-2">
                  <Tag className="m-0">
                    {KIND[item.target_kind].label}
                  </Tag>
                  <strong>{affectedElementName(draft, loaded?.draft ?? draft, item)}</strong>
                </span>
                <Text type="secondary" className="text-xs">
                  {item.reason}
                </Text>
              </div>
            </li>
          ))}
        </ul>
      </div>
    </Modal>
  );
  const heading = (
    <span className="flex flex-wrap items-center gap-2" aria-label={displayName(element) || title}>
      <span className={modal ? "text-lg" : undefined}>{title}</span>
      {technical && <Tag className="m-0 font-mono text-xs font-normal">{technical}</Tag>}
      {statusPill}
      {kind === "action" && <ActionDefinitionTag />}
    </span>
  );
  if (!modal) {
    const catalogTab = CATALOG_TAB_BY_KIND[kind];
    const catalogSessionSuffix = activeSessionId ? `?session=${encodeURIComponent(activeSessionId)}` : "";
    const catalogKindQuery = new URLSearchParams({ catalogTab });
    if (activeSessionId) catalogKindQuery.set("session", activeSessionId);
    const breadcrumb = (
      <Breadcrumb
        items={[
          { title: <Link to={`/workspaces/${workspace.id}/view`}>{workspace.name}</Link> },
          { title: <Link to={`/workspaces/${workspace.id}/objects${catalogSessionSuffix}`}>本体对象</Link> },
          { title: <Link to={`/workspaces/${workspace.id}/objects?${catalogKindQuery}`}>{CATALOG_TAB_LABELS[catalogTab]}</Link> },
          { title },
        ]}
      />
    );
    const pageTitle = (
      <span className="flex items-center gap-2">
        <Icon size={16} className="flex-none text-accent" />
        {heading}
      </span>
    );
    const pageNote = previewHash ? "待发布预览" : loaded?.session ? "建模会话草稿" : undefined;
    const pageContent = <PageBody>{separateBlocks ? main : <Panel fill>{main}</Panel>}</PageBody>;
    return (
      <div className="flex h-full min-h-0 flex-col bg-canvas">
        {tabs.length > 0 ? (
          <PageTabs
            title={pageTitle}
            note={pageNote}
            breadcrumb={breadcrumb}
            actions={actions}
            activeKey={selectedTab}
            onChange={(key) => !busy && selectTab(key as ElementTab)}
            items={tabItems.map((tab) => ({ ...tab, children: tab.key === selectedTab ? pageContent : null }))}
          />
        ) : <>
          <PageHeader title={pageTitle} note={pageNote} breadcrumb={breadcrumb}>{actions}</PageHeader>
          {pageContent}
        </>}
        {impact}
      </div>
    );
  }
  return (
    <Modal
      open={active}
      onCancel={close}
      mask={{ closable: !busy && !dirty && !impactPreview }}
      keyboard={!busy && !impactPreview}
      width={expanded ? "100%" : "var(--app-min-width)"}
      centered
      destroyOnHidden={false}
      closable={{ "aria-label": `关闭${NOUN[kind]}弹窗`, disabled: busy }}
      className="element-inspector"
      classNames={{
        container: expanded ? "element-inspector-content element-inspector-content-expanded" : "element-inspector-content",
        header: "element-inspector-header",
        body: "flex min-h-0 flex-1 flex-col overflow-hidden",
      }}
      footer={null}
      title={
        <div className="flex items-start gap-3 pr-8">
          <span className="mt-1 text-accent">
            <Icon className="size-icon" />
          </span>
          <div className="flex min-w-0 flex-1 flex-col">
            {heading}
          </div>
          <div className="flex items-center gap-1.5">{actions}</div>
        </div>
      }
    >
      {main}
      {impact}
    </Modal>
  );
}
