import { Alert, Button, Empty, Flex, Input, Select, Spin, Tabs, Tag, Typography } from "antd";
import { ArrowRight, ChevronDown, ChevronRight, RefreshCw, Tags } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { importApi, modelingApi } from "../../api/client";
import type {
  Draft,
  DraftIssue,
  DraftIssueCategory,
  ImportPreview,
  ImportProvenance,
  Material,
  ModelingSession,
  TargetKind,
  UnpublishedChange,
} from "../../api/types";
import type { ActorFilter, UnpublishedChangesState } from "../../hooks/useUnpublishedChanges";
import { byId } from "../../lib/coreModel";
import { ELEMENT_CATEGORIES, type ElementCategory } from "../../lib/elementCategories";
import { ElementCategoryTiles } from "../ElementCategoryTiles";
import { ImportReportDialog } from "../ImportReportDialog";
import { PanelToolbar, SectionTitle, StatusMark } from "../layout";
import { ISSUE_CATEGORY_LABEL, KIND } from "./elementMeta";
import {
  unpublishedElementNames,
  unpublishedEvidence,
  unpublishedSearchText,
  unpublishedTechnicalName,
} from "./reviewMeta";
import { UnpublishedChangeCard } from "./UnpublishedChangeCard";
import { UnpublishedChangeDetail } from "./UnpublishedChangeDetail";

const { Text } = Typography;

type SubTab = "changes" | "issues";

/** All element kinds reviewable in unpublished changes, including value_type. */
const CHANGE_CATEGORIES: ElementCategory[] = [
  ...ELEMENT_CATEGORIES.slice(0, 3),
  { key: "value_type", text: "值类型", icon: Tags, tone: "text-ink-2", background: "bg-canvas" },
  ...ELEMENT_CATEGORIES.slice(3),
];

const ACTOR_OPTIONS: { value: ActorFilter; label: string }[] = [
  { value: "all", label: "全部来源" },
  { value: "agent", label: "智能体" },
  { value: "human", label: "人工" },
  { value: "import", label: "导入" },
];

type ChangeGroup =
  | {
      type: "object";
      key: string;
      title: string;
      changed: boolean;
      objects: UnpublishedChange[];
      properties: UnpublishedChange[];
    }
  | {
      type: "kind";
      key: string;
      title: string;
      tone: string;
      members: UnpublishedChange[];
    };

const elementField = (item: UnpublishedChange, key: string) => {
  const value = (item.after ?? item.before) as unknown as Record<string, unknown> | null;
  return value?.[key];
};

const ownerOf = (item: UnpublishedChange) =>
  item.target_kind === "object_type"
    ? item.target_id
    : ((elementField(item, "owner_type_id") as string | undefined) ?? item.owner_label ?? "");

function ownerTitle(id: string, items: UnpublishedChange[], draft: Draft, fallback: string) {
  const change = items.find((candidate) => candidate.target_kind === "object_type" && candidate.target_id === id);
  if (change) {
    return String(elementField(change, "display_name") || change.display_name || elementField(change, "name") || fallback);
  }
  const existing = byId(draft.object_types, id);
  return existing?.display_name || existing?.name || fallback || "未知对象";
}

function buildChangeGroups(
  visible: UnpublishedChange[],
  others: ElementCategory[],
  items: UnpublishedChange[],
  draft: Draft,
): ChangeGroup[] {
  const byOwner = new Map<string, { objects: UnpublishedChange[]; properties: UnpublishedChange[] }>();
  for (const item of visible) {
    if (item.target_kind !== "object_type" && item.target_kind !== "property") continue;
    const owner = ownerOf(item);
    const entry = byOwner.get(owner) ?? { objects: [], properties: [] };
    (item.target_kind === "object_type" ? entry.objects : entry.properties).push(item);
    byOwner.set(owner, entry);
  }
  const objectGroups: ChangeGroup[] = [...byOwner].map(([owner, entry]) => ({
    type: "object",
    key: `object:${owner}`,
    title: ownerTitle(owner, items, draft, entry.properties.find((m) => m.owner_label)?.owner_label ?? ""),
    changed: items.some((candidate) => candidate.target_kind === "object_type" && candidate.target_id === owner),
    ...entry,
  }));
  const coveredKinds = new Set<TargetKind>(["object_type", "property"]);
  const kindGroups: ChangeGroup[] = others
    .filter((category) => category.key !== "object_type" && category.key !== "property")
    .map((category) => {
      coveredKinds.add(category.key);
      return {
        type: "kind" as const,
        key: category.key,
        title: category.text,
        tone: category.tone,
        members: visible.filter((item) => item.target_kind === category.key),
      };
    })
    .filter((group) => group.members.length);
  // Catch-all for any target_kind not listed in `others` so no change is silently dropped.
  const remainingByKind = new Map<TargetKind, UnpublishedChange[]>();
  for (const item of visible) {
    if (coveredKinds.has(item.target_kind)) continue;
    const list = remainingByKind.get(item.target_kind) ?? [];
    list.push(item);
    remainingByKind.set(item.target_kind, list);
  }
  const extraGroups: ChangeGroup[] = [...remainingByKind].map(([targetKind, members]) => ({
    type: "kind",
    key: targetKind,
    title: KIND[targetKind]?.label ?? targetKind,
    tone: "text-ink-2",
    members,
  }));
  return [...objectGroups, ...kindGroups, ...extraGroups];
}

function isTargetKind(value: string | null | undefined): value is TargetKind {
  return Boolean(value && value in KIND);
}

function issueTargetId(issue: DraftIssue): string | null {
  return issue.target_id ?? issue.element_id ?? null;
}

function issueCategoryLabel(category?: string): string {
  if (!category) return "待完善";
  return ISSUE_CATEGORY_LABEL[category as DraftIssueCategory] ?? category;
}

function extractImportProvenance(preview: ImportPreview): Map<string, ImportProvenance[]> {
  const byElement = new Map<string, ImportProvenance[]>();
  if (preview.element_provenance) {
    for (const [elementId, entries] of Object.entries(preview.element_provenance)) {
      if (!entries?.length) continue;
      byElement.set(
        elementId,
        entries.map((entry) => ({
          ...entry,
          source_name: entry.source_name || preview.filename,
        })),
      );
    }
    return byElement;
  }
  for (const issue of preview.report?.issues ?? []) {
    if (!issue.target_element_ids?.length) continue;
    const lineStart = issue.source_locator?.line_start ?? issue.source_locator?.line ?? null;
    const lineEnd = issue.source_locator?.line_end ?? lineStart;
    if (lineStart === null && !issue.original && !issue.source_path) continue;
    const provenance: ImportProvenance = {
      material_id: preview.material_id,
      source_name: preview.filename,
      source_path: issue.source_path || null,
      json_pointer: issue.source_locator?.json_pointer ?? null,
      line_start: lineStart,
      line_end: lineEnd,
      quote: issue.original ?? null,
      message: issue.message || null,
    };
    for (const elementId of issue.target_element_ids) {
      const list = byElement.get(elementId) ?? [];
      list.push(provenance);
      byElement.set(elementId, list);
    }
  }
  return byElement;
}

type Props = {
  session: ModelingSession | null;
  unpublished: UnpublishedChangesState;
  running: boolean;
  loading?: boolean;
  canEdit?: boolean;
  baseVersionLabel?: string;
  onInspect?: (kind: TargetKind, id: string) => void;
};

export function UnpublishedChangesPanel(props: Props) {
  if (props.loading || (props.unpublished.loading && !props.unpublished.items.length && !props.unpublished.publishIssues)) {
    return (
      <Flex vertical align="center" gap="small" className="p-6" role="status">
        <Spin />
        <Text type="secondary">正在加载未发布修改…</Text>
      </Flex>
    );
  }
  if (props.unpublished.error && !props.unpublished.items.length && !props.unpublished.publishIssues) {
    return (
      <Flex vertical gap="small" className="p-6">
        <Alert type="error" showIcon title={props.unpublished.error} />
        <Button size="small" className="self-start" onClick={props.unpublished.recheck}>
          重新加载
        </Button>
      </Flex>
    );
  }
  if (!props.session) {
    return <Empty className="m-0 p-6" description="向智能体描述场景并开始建模，未发布修改会出现在这里" />;
  }
  return <UnpublishedChangesReview key={props.session.id} {...props} session={props.session} />;
}

function UnpublishedChangesReview({
  session,
  unpublished,
  running,
  canEdit = true,
  baseVersionLabel,
  onInspect,
}: Props & { session: ModelingSession }) {
  const [subTab, setSubTab] = useState<SubTab>("changes");
  const [kind, setKind] = useState<TargetKind | null>(null);
  const [query, setQuery] = useState("");
  const [toggled, setToggled] = useState(new Set<string>());
  const [openTargetId, setOpenTargetId] = useState<string | null>(null);
  const [reportOpen, setReportOpen] = useState(false);
  const [undoToast, setUndoToast] = useState("");
  const [materials, setMaterials] = useState<Material[]>([]);
  const [importPreview, setImportPreview] = useState<ImportPreview | null>(null);

  useEffect(() => {
    let active = true;
    const loader = modelingApi.materials;
    if (!loader) return;
    loader(session.workspace_id)
      .then((res) => {
        if (active) setMaterials(res.items);
      })
      .catch(() => {
        // Material names are optional enrichment for evidence popovers.
      });
    return () => {
      active = false;
    };
  }, [session.workspace_id]);

  const importAdapter = session.import_source?.adapter;
  const importReportId = session.import_source?.report_id;
  useEffect(() => {
    if (!importAdapter || !importReportId || !importApi.get) {
      setImportPreview(null);
      return;
    }
    let active = true;
    importApi
      .get(session.workspace_id, { adapter: importAdapter, report_id: importReportId })
      .then((preview) => {
        if (active) setImportPreview(preview);
      })
      .catch(() => {
        if (active) setImportPreview(null);
      });
    return () => {
      active = false;
    };
  }, [session.workspace_id, importAdapter, importReportId]);

  useEffect(() => {
    if (!undoToast) return;
    const timer = window.setTimeout(() => setUndoToast(""), 7000);
    return () => window.clearTimeout(timer);
  }, [undoToast]);

  const materialsById = useMemo(
    () => new Map(materials.map((m) => [m.id, m])),
    [materials],
  );
  const provenanceByTarget = useMemo(
    () => (importPreview ? extractImportProvenance(importPreview) : new Map<string, ImportProvenance[]>()),
    [importPreview],
  );
  const items = unpublished.items;
  const issues = useMemo(
    () => unpublished.publishIssues?.issues ?? [],
    [unpublished.publishIssues?.issues],
  );
  const warnings = useMemo(
    () => unpublished.publishIssues?.warnings ?? [],
    [unpublished.publishIssues?.warnings],
  );
  const issuesByTarget = useMemo(() => {
    const map = new Map<string, DraftIssue[]>();
    for (const issue of issues) {
      const targetId = issueTargetId(issue);
      if (!targetId) continue;
      const list = map.get(targetId) ?? [];
      list.push(issue);
      map.set(targetId, list);
    }
    return map;
  }, [issues]);

  const categories = CHANGE_CATEGORIES.filter((category) =>
    items.some((item) => item.target_kind === category.key),
  );
  const terms = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const matchesKind = (item: UnpublishedChange) => !kind || item.target_kind === kind;
  const matchesSearch = (item: UnpublishedChange) => {
    if (!terms.length) return true;
    const text = unpublishedSearchText(item, items, session.draft);
    return terms.every((term) => text.includes(term));
  };
  const visible = items.filter((item) => matchesKind(item) && matchesSearch(item));
  const hasLocalFilter = Boolean(kind || terms.length);
  const hasFilters = Boolean(hasLocalFilter || unpublished.actorFilter !== "all");
  // Disable undo while refreshing or while the rendered list lags behind the current session revision.
  const undoDisabled =
    unpublished.busy ||
    unpublished.loading ||
    running ||
    (unpublished.loadedRevision !== null && unpublished.loadedRevision !== session.revision);

  const groups =
    kind && kind !== "property"
      ? null
      : buildChangeGroups(visible, kind ? [] : categories, items, session.draft);
  const objectFoldView = terms.length > 0 ? "search" : kind === "property" ? "property" : "all";
  const foldKey = (group: ChangeGroup) =>
    group.type === "object" ? `${objectFoldView}:${group.key}` : group.key;
  const isOpen = (group: ChangeGroup) =>
    (group.type === "object" ? objectFoldView !== "all" : true) !== toggled.has(foldKey(group));
  const flip = (group: ChangeGroup) => {
    const key = foldKey(group);
    setToggled((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const openItem = openTargetId ? items.find((entry) => entry.target_id === openTargetId) : undefined;
  const namesMap = useMemo(() => unpublishedElementNames(session.draft, items), [session.draft, items]);

  const handleUndo = async (target: UnpublishedChange) => {
    if (undoDisabled) return;
    const result = await unpublished.undo(target);
    if (!result) return;
    const targetIds = new Set(result.undone_targets.map((t) => t.target_id));
    if (openTargetId && targetIds.has(openTargetId)) {
      setOpenTargetId(null);
    }
    const extraTargets = result.undone_targets.filter((t) => t.target_id !== target.target_id);
    if (extraTargets.length > 0) {
      const extraNames = extraTargets
        .slice(0, 4)
        .map((t) => namesMap.get(t.target_id) ?? t.target_id)
        .join("、");
      const suffix = extraTargets.length > 4 ? ` 等 ${extraTargets.length} 项` : "";
      setUndoToast(
        `已撤销「${target.display_name}」，同时级联撤销：${extraNames}${suffix}（共 ${result.undone_event_ids.length} 条变更）`,
      );
    } else {
      setUndoToast(`已撤销「${target.display_name}」的修改（${result.undone_event_ids.length} 条变更）`);
    }
  };

  const clearFilters = () => {
    setQuery("");
    setKind(null);
    unpublished.setActorFilter("all");
  };

  const renderCard = (item: UnpublishedChange) => (
    <UnpublishedChangeCard
      key={item.target_id}
      item={item}
      technical={unpublishedTechnicalName(item, items, session.draft)}
      evidence={unpublishedEvidence(item, materialsById)}
      provenance={provenanceByTarget.get(item.target_id) ?? []}
      issues={issuesByTarget.get(item.target_id) ?? []}
      error={unpublished.itemErrors[item.target_id]}
      busy={undoDisabled}
      undoing={Boolean(item.undo_event_id && unpublished.undoingEventId === item.undo_event_id)}
      canEdit={canEdit && !session.abandoned_at}
      onOpen={(entry) => setOpenTargetId(entry.target_id)}
      onUndo={(entry) => void handleUndo(entry)}
      onFocusBlocker={(targetId) => {
        if (items.some((entry) => entry.target_id === targetId)) {
          setOpenTargetId(targetId);
        }
      }}
    />
  );

  const loadMoreBar = unpublished.nextCursor ? (
    <div className="flex flex-col items-center gap-1 p-3">
      {hasLocalFilter && (
        <Text type="secondary" className="text-xs">
          当前仅在已加载的 {items.length} / {unpublished.total} 项中筛选，可继续加载更多记录
        </Text>
      )}
      <Button
        size="small"
        loading={unpublished.loadingMore}
        disabled={unpublished.loading}
        onClick={() => void unpublished.loadMore()}
      >
        加载更多
      </Button>
    </div>
  ) : null;

  const primaryIssue = issues[0];
  const primaryIssueKind = primaryIssue && isTargetKind(primaryIssue.target_kind) ? primaryIssue.target_kind : null;
  const primaryIssueTargetId = primaryIssue ? issueTargetId(primaryIssue) : null;
  const locatePrimaryIssue = () => {
    if (primaryIssueKind && primaryIssueTargetId && onInspect) {
      onInspect(primaryIssueKind, primaryIssueTargetId);
    } else {
      setSubTab("issues");
    }
  };

  return (
    <div className="flex h-full min-h-0 flex-col" aria-label="未发布修改面板" aria-busy={unpublished.busy || running}>
      {session.import_source && (
        <>
          <PanelToolbar>
            <Text type="secondary">文件导入 · {session.import_source.adapter}</Text>
            {canEdit && (
              <Button size="small" onClick={() => setReportOpen(true)}>
                查看导入报告
              </Button>
            )}
          </PanelToolbar>
          {canEdit && (
            <ImportReportDialog
              open={reportOpen}
              source={session.import_source}
              session={session}
              onClose={() => setReportOpen(false)}
            />
          )}
        </>
      )}
      {running && <Alert type="info" showIcon title="智能体正在建模，完成后将刷新未发布修改…" />}
      {unpublished.error && <Alert type="error" showIcon title={unpublished.error} />}
      <Tabs
        size="small"
        activeKey={subTab}
        onChange={(value) => setSubTab(value as SubTab)}
        renderTabBar={(props, DefaultTabBar) => <PanelToolbar tabBar={<DefaultTabBar {...props} />} />}
        items={[
          {
            key: "changes",
            label: (
              <span className="text-xs">
                修改清单
                <span className="ml-1 tabular-nums text-muted">{unpublished.total}</span>
              </span>
            ),
          },
          {
            key: "issues",
            label: (
              <span className={`text-xs ${issues.length > 0 || unpublished.issuesError ? "text-danger" : ""}`}>
                发布前问题
                <span className={`ml-1 tabular-nums ${issues.length > 0 || unpublished.issuesError ? "text-danger" : "text-muted"}`}>
                  {issues.length}
                </span>
              </span>
            ),
          },
        ]}
      />
      {subTab === "changes" ? (
        <>
          <div className="flex flex-col gap-2 border-b border-rule-soft bg-surface px-4 py-2.5">
            {categories.length > 0 && (
              <ElementCategoryTiles
                label="修改分类"
                categories={categories}
                count={(k) => items.filter((i) => i.target_kind === k && matchesSearch(i)).length}
                allTotal={items.filter(matchesSearch).length}
                selected={kind}
                onSelect={setKind}
              />
            )}
            <div className="flex min-w-0 items-center gap-2">
              <Input.Search
                allowClear
                size="small"
                aria-label="搜索未发布修改"
                placeholder="搜索名称、英文标识或修改人…"
                className="min-w-0 flex-1"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
              <Select
                size="small"
                aria-label="筛选修改来源"
                className="w-24 shrink-0"
                value={unpublished.actorFilter}
                options={ACTOR_OPTIONS}
                onChange={(value) => unpublished.setActorFilter(value)}
              />
            </div>
          </div>
          <div className="relative min-h-0 flex-1 overflow-auto bg-surface p-3" role="list" aria-busy={unpublished.loading}>
            {unpublished.loading && (
              <div className="absolute inset-0 z-10 flex justify-center bg-surface/60 pt-8" role="status" aria-label="正在加载未发布修改">
                <Spin />
              </div>
            )}
            <div className="flex flex-col gap-2.5">
              {primaryIssue && (
                <Alert
                  type="warning"
                  showIcon
                  className="of-publish-issue-bar"
                  title={
                    <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-xs">
                      <span className="font-semibold text-warning">发布前问题 · {issues.length} 项</span>
                      <span className="text-ink-2">
                        {primaryIssue.message}
                        {issues.length > 1 ? ` 等 ${issues.length} 项` : ""}
                      </span>
                    </div>
                  }
                  action={
                    <Button
                      size="small"
                      icon={<ArrowRight size={13} />}
                      iconPlacement="end"
                      onClick={locatePrimaryIssue}
                    >
                      定位修复
                    </Button>
                  }
                />
              )}
              {visible.length || unpublished.loading ? (
                <>
                  {groups ? (
                    groups.map((group) => {
                      const open = isOpen(group);
                      if (group.type === "kind") {
                        return (
                          <section key={group.key} aria-label={`${group.title}修改`} className="flex flex-col gap-2">
                            <button
                              type="button"
                              aria-expanded={open}
                              onClick={() => flip(group)}
                              className="sticky top-0 z-1 flex w-full cursor-pointer items-center gap-1.5 rounded-sm border border-rule-soft bg-rail px-2.5 py-1 text-left text-xs font-semibold text-ink-2 hover:border-rule"
                            >
                              {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                              <span className={group.tone}>{group.title}</span>
                              <span className="tabular-nums text-muted">{group.members.length}</span>
                            </button>
                            {open && group.members.map(renderCard)}
                          </section>
                        );
                      }
                      return (
                        <section key={group.key} aria-label={`${group.title}修改`} className="flex flex-col gap-2">
                          {group.objects.length ? (
                            group.objects.map(renderCard)
                          ) : (
                            <div className="flex items-center gap-2 rounded-sm border border-rule-soft bg-rail px-3 py-1.5 text-xs text-muted">
                              <span className="font-medium text-ink-2">{group.title}</span>
                              {!group.changed && <span>本会话未修改此对象本身</span>}
                            </div>
                          )}
                          {group.properties.length > 0 && (
                            <div className="flex flex-col gap-2">
                              <button
                                type="button"
                                aria-expanded={open}
                                aria-label={`${open ? "收起" : "展开"} ${group.title} 的属性（${group.properties.length}）`}
                                onClick={() => flip(group)}
                                className="flex w-full cursor-pointer items-center gap-1.5 rounded-sm border border-rule-soft bg-rail px-3 py-1.5 text-left text-xs text-muted hover:border-rule hover:text-ink"
                              >
                                {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                                <span>属性</span>
                                <span className="tabular-nums font-medium">{group.properties.length}</span>
                              </button>
                              {open && (
                                <div className="ml-2 flex flex-col gap-2 border-l-2 border-rule-soft pl-3">
                                  {group.properties.map(renderCard)}
                                </div>
                              )}
                            </div>
                          )}
                        </section>
                      );
                    })
                  ) : (
                    visible.map(renderCard)
                  )}
                  {loadMoreBar}
                </>
              ) : (
                <div className="flex flex-col items-center">
                  <Empty
                    className="py-6"
                    description={
                      hasLocalFilter && unpublished.nextCursor
                        ? `已加载的 ${items.length} / ${unpublished.total} 项中没有符合条件的修改`
                        : hasFilters
                          ? "没有符合条件的修改"
                          : "当前没有未发布的修改"
                    }
                  >
                    <div className="flex flex-wrap justify-center gap-2">
                      {unpublished.nextCursor && (
                        <Button
                          size="small"
                          type="primary"
                          loading={unpublished.loadingMore}
                          disabled={unpublished.loading}
                          onClick={() => void unpublished.loadMore()}
                        >
                          加载更多
                        </Button>
                      )}
                      {hasFilters && (
                        <Button size="small" onClick={clearFilters}>
                          清除筛选
                        </Button>
                      )}
                    </div>
                  </Empty>
                </div>
              )}
            </div>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-rule-soft bg-rail px-4 py-2 text-xs text-muted">
            <span className="inline-flex flex-wrap items-center gap-1.5 tabular-nums">
              <span>显示 {visible.length} / {unpublished.total} 项</span>
              {issues.length > 0 && (
                <span className="text-warning">· {issues.length} 项阻塞校验</span>
              )}
            </span>
            {undoToast ? (
              <Text className="text-xs" role="status">
                {undoToast}
              </Text>
            ) : (
              baseVersionLabel && <span className="tabular-nums text-muted">{baseVersionLabel}</span>
            )}
          </div>
        </>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col">
          <div className="flex items-center justify-between gap-2 border-b border-rule-soft px-4 py-2">
            {unpublished.issuesLoading ? (
              <Text type="secondary" className="text-xs">
                正在检查发布前问题…
              </Text>
            ) : unpublished.issuesError ? (
              <StatusMark state="error" label="发布前检查失败" />
            ) : !unpublished.publishIssues ? (
              <Text type="secondary" className="text-xs">
                尚未检查发布前问题
              </Text>
            ) : !unpublished.publishIssues.publishable || issues.length > 0 ? (
              <StatusMark
                state="error"
                label={issues.length > 0 ? `${issues.length} 项发布前问题待处理` : "当前草稿暂不可发布"}
              />
            ) : (
              <StatusMark state="mapped" label="当前草稿满足发布条件" />
            )}
            <Button
              size="small"
              type="text"
              loading={unpublished.issuesLoading}
              icon={<RefreshCw size={13} />}
              onClick={unpublished.recheck}
            >
              重新检查
            </Button>
          </div>
          <div className="min-h-0 flex-1 overflow-auto bg-surface p-3">
            {unpublished.issuesLoading && !unpublished.publishIssues ? (
              <Flex vertical align="center" gap="small" className="p-6" role="status">
                <Spin />
                <Text type="secondary">正在检查发布前问题…</Text>
              </Flex>
            ) : unpublished.issuesError ? (
              <div className="flex flex-col gap-2 p-2">
                <Alert type="error" showIcon title={unpublished.issuesError} />
                <Button size="small" className="self-start" onClick={unpublished.recheck}>
                  重试
                </Button>
              </div>
            ) : !unpublished.publishIssues ? (
              <Empty className="py-6" description="暂无检查结果" />
            ) : issues.length === 0 && warnings.length === 0 && unpublished.publishIssues.publishable ? (
              <Empty className="py-6" description="暂无发布前问题，可以直接前往发布页预览发布" />
            ) : (
              <div className="flex flex-col gap-3">
                {issues.length > 0 && (
                  <ul className="m-0 flex list-none flex-col gap-2 p-0" aria-label="发布前问题列表">
                    {issues.map((issue, index) => {
                      const targetKind = isTargetKind(issue.target_kind) ? issue.target_kind : null;
                      const targetId = issueTargetId(issue);
                      const targetName = targetId ? namesMap.get(targetId) : undefined;
                      return (
                        <li
                          key={`${issue.code}:${targetId ?? index}:${index}`}
                          className="of-change-card flex flex-col gap-1.5 px-3 py-2.5"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <Tag className="m-0">{issueCategoryLabel(issue.category)}</Tag>
                              {targetKind && <Tag className="m-0">{KIND[targetKind].label}</Tag>}
                              {targetKind && targetId && onInspect ? (
                                <Button
                                  type="link"
                                  size="small"
                                  className="h-auto p-0 text-xs font-medium"
                                  onClick={() => onInspect(targetKind, targetId)}
                                >
                                  {targetName || targetId}
                                </Button>
                              ) : targetName ? (
                                <span className="text-xs font-medium text-ink">{targetName}</span>
                              ) : null}
                            </div>
                            {targetKind && targetId && onInspect && (
                              <Button
                                size="small"
                                icon={<ArrowRight size={12} />}
                                iconPlacement="end"
                                onClick={() => onInspect(targetKind, targetId)}
                              >
                                定位修复
                              </Button>
                            )}
                          </div>
                          <Text className="text-xs text-ink-2">{issue.message}</Text>
                        </li>
                      );
                    })}
                  </ul>
                )}
                {warnings.length > 0 && (
                  <section className="flex flex-col gap-2 rounded-md border border-rule-soft bg-rail px-3 py-2.5" aria-label="发布提示">
                    <SectionTitle title="提示信息" note={`${warnings.length} 条`} />
                    <ul className="m-0 flex list-none flex-col gap-1 p-0">
                      {warnings.map((warning, index) => (
                        <li key={`${warning.code ?? "warn"}:${index}`} className="text-xs text-muted">
                          {warning.message}
                        </li>
                      ))}
                    </ul>
                  </section>
                )}
              </div>
            )}
          </div>
          {baseVersionLabel && (
            <div className="flex items-center justify-between gap-2 border-t border-rule-soft bg-rail px-4 py-2 text-xs text-muted">
              <span className="tabular-nums">
                {issues.length > 0 ? `共 ${issues.length} 项发布前问题` : "发布前校验通过"}
              </span>
              <span className="tabular-nums">{baseVersionLabel}</span>
            </div>
          )}
        </div>
      )}
      {openItem && (
        <UnpublishedChangeDetail
          item={openItem}
          items={items}
          draft={session.draft}
          technical={unpublishedTechnicalName(openItem, items, session.draft)}
          evidence={unpublishedEvidence(openItem, materialsById)}
          provenance={provenanceByTarget.get(openItem.target_id) ?? []}
          issues={issuesByTarget.get(openItem.target_id) ?? []}
          error={unpublished.itemErrors[openItem.target_id]}
          busy={undoDisabled}
          undoing={Boolean(
            openItem.undo_event_id && unpublished.undoingEventId === openItem.undo_event_id,
          )}
          canEdit={canEdit && !session.abandoned_at}
          workspaceId={session.workspace_id}
          sessionId={session.id}
          sessionRevision={session.revision}
          onUndo={(entry) => void handleUndo(entry)}
          onInspect={
            onInspect
              ? (targetKind, targetId) => {
                  setOpenTargetId(null);
                  onInspect(targetKind, targetId);
                }
              : undefined
          }
          onClose={() => setOpenTargetId(null)}
        />
      )}
    </div>
  );
}
