import { Alert, Button, Empty, Flex, Input, Select, Spin, Tabs, Tag, Typography } from "antd";
import { ChevronDown, ChevronRight, RefreshCw } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { modelingApi } from "../../api/client";
import type {
  Draft,
  DraftIssue,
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
  const kindGroups: ChangeGroup[] = others
    .filter((category) => category.key !== "object_type" && category.key !== "property")
    .map((category) => ({
      type: "kind" as const,
      key: category.key,
      title: category.text,
      tone: category.tone,
      members: visible.filter((item) => item.target_kind === category.key),
    }))
    .filter((group) => group.members.length);
  return [...objectGroups, ...kindGroups];
}

function isTargetKind(value: string | null | undefined): value is TargetKind {
  return Boolean(value && value in KIND);
}

type Props = {
  session: ModelingSession | null;
  unpublished: UnpublishedChangesState;
  running: boolean;
  loading?: boolean;
  canEdit?: boolean;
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
        <Alert type="error" showIcon message={props.unpublished.error} />
        <Button size="small" className="self-start" onClick={props.unpublished.reload}>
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

  useEffect(() => {
    if (!undoToast) return;
    const timer = window.setTimeout(() => setUndoToast(""), 7000);
    return () => window.clearTimeout(timer);
  }, [undoToast]);

  const materialsById = useMemo(
    () => new Map(materials.map((m) => [m.id, m])),
    [materials],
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
      if (!issue.target_id) continue;
      const list = map.get(issue.target_id) ?? [];
      list.push(issue);
      map.set(issue.target_id, list);
    }
    return map;
  }, [issues]);

  const categories = ELEMENT_CATEGORIES.filter((category) =>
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
  const hasFilters = Boolean(kind || terms.length || unpublished.actorFilter !== "all");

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
    if (unpublished.busy || running) return;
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
      issues={issuesByTarget.get(item.target_id) ?? []}
      error={unpublished.itemErrors[item.target_id]}
      busy={unpublished.busy || running}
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
              onChanged={() => unpublished.reload()}
            />
          )}
        </>
      )}
      {running && <Alert type="info" showIcon message="智能体正在建模，完成后将刷新未发布修改…" />}
      {unpublished.error && <Alert type="error" showIcon message={unpublished.error} />}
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
              <span className={`text-xs ${issues.length > 0 ? "text-danger" : ""}`}>
                发布前问题
                <span className={`ml-1 tabular-nums ${issues.length > 0 ? "text-danger" : "text-muted"}`}>
                  {issues.length}
                </span>
              </span>
            ),
          },
        ]}
      />
      {subTab === "changes" ? (
        <>
          <div className="flex flex-col gap-2 border-b border-rule px-4 py-2">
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
          <div className="relative min-h-0 flex-1 overflow-auto" role="list" aria-busy={unpublished.loading}>
            {unpublished.loading && (
              <div className="absolute inset-0 z-10 flex justify-center bg-surface/60 pt-8" role="status" aria-label="正在加载未发布修改">
                <Spin />
              </div>
            )}
            {visible.length || unpublished.loading ? (
              <>
                {groups ? (
                  groups.map((group) => {
                    const open = isOpen(group);
                    if (group.type === "kind") {
                      return (
                        <section key={group.key} aria-label={`${group.title}修改`}>
                          <button
                            type="button"
                            aria-expanded={open}
                            onClick={() => flip(group)}
                            className="sticky top-0 z-1 flex w-full items-center gap-2 border-b border-rule bg-surface-raised px-4 py-1.5 text-left text-xs font-semibold text-ink-2"
                          >
                            {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                            <span className={group.tone}>{group.title}</span>
                            <span className="tabular-nums text-muted">{group.members.length}</span>
                          </button>
                          {open && group.members.map(renderCard)}
                        </section>
                      );
                    }
                    return (
                      <section key={group.key} aria-label={`${group.title}修改`}>
                        {group.objects.length ? (
                          group.objects.map(renderCard)
                        ) : (
                          <div className="flex items-center gap-2 border-b border-rule-soft bg-surface-raised px-4 py-1.5 text-xs text-muted">
                            <span>{group.title}</span>
                            {!group.changed && <span>本会话未修改此对象本身</span>}
                          </div>
                        )}
                        {group.properties.length > 0 && (
                          <>
                            <button
                              type="button"
                              aria-expanded={open}
                              aria-label={`${open ? "收起" : "展开"} ${group.title} 的属性（${group.properties.length}）`}
                              onClick={() => flip(group)}
                              className="flex w-full items-center gap-1 border-b border-rule-soft bg-surface-raised px-4 py-1 pl-8 text-left text-xs text-muted hover:text-ink"
                            >
                              {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                              <span>属性</span>
                              <span className="tabular-nums">{group.properties.length}</span>
                            </button>
                            {open && <div className="pl-4">{group.properties.map(renderCard)}</div>}
                          </>
                        )}
                      </section>
                    );
                  })
                ) : (
                  visible.map(renderCard)
                )}
                {unpublished.nextCursor && (
                  <div className="flex justify-center p-3">
                    <Button
                      size="small"
                      loading={unpublished.loadingMore}
                      onClick={() => void unpublished.loadMore()}
                    >
                      加载更多
                    </Button>
                  </div>
                )}
              </>
            ) : (
              <Empty
                className="py-6"
                description={hasFilters ? "没有符合条件的修改" : "当前没有未发布的修改"}
              >
                {hasFilters && (
                  <Button size="small" onClick={clearFilters}>
                    清除筛选
                  </Button>
                )}
              </Empty>
            )}
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-rule bg-surface-raised px-4 py-2 text-xs">
            <Text type="secondary" className="text-xs">
              显示 {visible.length} / {unpublished.total} 项
            </Text>
            {undoToast && (
              <Text className="text-xs" role="status">
                {undoToast}
              </Text>
            )}
          </div>
        </>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col">
          <div className="flex items-center justify-between gap-2 border-b border-rule px-4 py-2">
            {unpublished.issuesLoading && !unpublished.publishIssues ? (
              <Text type="secondary" className="text-xs">
                正在检查发布前问题…
              </Text>
            ) : issues.length > 0 ? (
              <StatusMark state="error" label={`${issues.length} 项发布前问题待处理`} />
            ) : (
              <StatusMark state="mapped" label="当前草稿满足发布条件" />
            )}
            <Button
              size="small"
              type="text"
              loading={unpublished.issuesLoading}
              icon={<RefreshCw size={13} />}
              onClick={unpublished.reload}
            >
              重新检查
            </Button>
          </div>
          <div className="min-h-0 flex-1 overflow-auto">
            {unpublished.issuesError ? (
              <div className="flex flex-col gap-2 p-4">
                <Alert type="error" showIcon message={unpublished.issuesError} />
                <Button size="small" className="self-start" onClick={unpublished.reload}>
                  重试
                </Button>
              </div>
            ) : issues.length === 0 && warnings.length === 0 ? (
              <Empty className="py-6" description="暂无发布前问题，可以直接前往发布页预览发布" />
            ) : (
              <div className="flex flex-col">
                {issues.length > 0 && (
                  <ul className="m-0 flex list-none flex-col p-0" aria-label="发布前问题列表">
                    {issues.map((issue, index) => {
                      const targetKind = isTargetKind(issue.target_kind) ? issue.target_kind : null;
                      const targetName = issue.target_id ? namesMap.get(issue.target_id) : undefined;
                      return (
                        <li
                          key={`${issue.code}:${issue.target_id ?? index}:${index}`}
                          className="flex flex-col gap-1 border-b border-rule-soft px-4 py-2"
                        >
                          <div className="flex flex-wrap items-center gap-1">
                            <Tag className="m-0">{ISSUE_CATEGORY_LABEL[issue.category]}</Tag>
                            {targetKind && <Tag className="m-0">{KIND[targetKind].label}</Tag>}
                            {targetKind && issue.target_id && onInspect ? (
                              <Button
                                type="link"
                                size="small"
                                className="h-auto p-0 text-xs"
                                onClick={() => onInspect(targetKind, issue.target_id!)}
                              >
                                {targetName || issue.target_id}
                              </Button>
                            ) : targetName ? (
                              <span className="text-xs font-medium text-ink">{targetName}</span>
                            ) : null}
                          </div>
                          <Text className="text-xs text-ink-2">{issue.message}</Text>
                        </li>
                      );
                    })}
                  </ul>
                )}
                {warnings.length > 0 && (
                  <section className="flex flex-col gap-2 p-4" aria-label="发布提示">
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
        </div>
      )}
      {openItem && (
        <UnpublishedChangeDetail
          item={openItem}
          items={items}
          draft={session.draft}
          technical={unpublishedTechnicalName(openItem, items, session.draft)}
          evidence={unpublishedEvidence(openItem, materialsById)}
          issues={issuesByTarget.get(openItem.target_id) ?? []}
          error={unpublished.itemErrors[openItem.target_id]}
          busy={unpublished.busy || running}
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
