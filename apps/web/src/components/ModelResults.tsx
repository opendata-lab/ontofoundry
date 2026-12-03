import { Alert, Button, Empty, Input, Table, Tabs, Tooltip, Typography } from "antd";
import { Rocket } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import type { Draft, DraftIssue, ElementChange, ModelingSession, TargetKind, TypeGraph } from "../api/types";
import type { ElementRequest } from "../lib/elementInspector";
import type { UnpublishedChangesState } from "../hooks/useUnpublishedChanges";
import { VALUE_KINDS, byId } from "../lib/coreModel";
import { documentDisplayText } from "../lib/instanceDisplay";
import { METRIC_KINDS } from "../lib/metricEditing";
import { BINDING_MODES } from "../lib/objectMapping";
import { draftGraph } from "../lib/semanticExplorer";
import { Panel as ResultPanel, PanelToolbar, StatusMark, type StatusState } from "./layout";
import { ElementCategoryTiles } from "./ElementCategoryTiles";
import { ActionDefinitionTag } from "./elements/ActionPanel";
import { ElementModal } from "./elements/ElementInspector";
import { OntologyGraph } from "./OntologyGraph";
import { UnpublishedChangesPanel } from "./proposals/UnpublishedChangesPanel";

const { Text } = Typography;

type Row = { id: string; kind: TargetKind; name: string; technical: string; description: string; deleted?: boolean };

const CHANGE: Record<ElementChange["change"], { text: string; state: StatusState }> = {
  created: { text: "新增", state: "mapped" },
  updated: { text: "已修改", state: "info" },
  deleted: { text: "待删除", state: "error" },
};

// Instances accepted against definitions this session has not published yet (IS-04).
const staged = (instance: { state?: string }) => (instance.state === "staged" ? "待发布 · " : "");

function rowsOf(draft: Draft, kind: TargetKind): Row[] {
  const row = (id: string, name: string, technical: string, description: string): Row => ({ id, kind, name, technical, description });
  switch (kind) {
    case "object_type":
      return draft.object_types.map((o) => row(o.id, o.display_name || o.name, o.name, o.description));
    case "link_type":
      return draft.link_types.map((l) =>
        row(
          l.id,
          l.display_name || l.name,
          "",
          `${(byId(draft.object_types, l.source_type_id)?.display_name || byId(draft.object_types, l.source_type_id)?.name) ?? "?"} → ${(byId(draft.object_types, l.target_type_id)?.display_name || byId(draft.object_types, l.target_type_id)?.name) ?? "?"}`,
        ),
      );
    case "property":
      return draft.properties.map((p) =>
        row(
          p.id,
          p.display_name || p.name,
          p.name,
          `${(byId(draft.object_types, p.owner_type_id)?.display_name || byId(draft.object_types, p.owner_type_id)?.name) ?? "?"} · ${VALUE_KINDS[p.value_kind]}`,
        ),
      );
    case "rule":
      return draft.rules.map((r) => row(r.id, r.display_name || r.name, r.name, r.expression));
    case "metric":
      return draft.metrics.map((m) =>
        row(m.id, m.display_name || m.name, m.name, `${METRIC_KINDS[m.kind]}${m.description ? " · " + m.description : ""}`),
      );
    case "dataset":
      return draft.datasets.map((d) => row(d.id, d.name, [d.schema_name, d.table_name].filter(Boolean).join("."), d.description));
    case "mapping":
      return draft.mappings.map((m) =>
        row(
          m.id,
          (byId(draft.object_types, m.type_id)?.display_name || byId(draft.object_types, m.type_id)?.name) ?? "?",
          BINDING_MODES[m.binding_mode] ?? m.binding_mode,
          m.sources.map((s) => byId(draft.datasets, s.dataset_id)?.name ?? "?").join("、"),
        ),
      );
    case "material_object":
      return draft.material_objects.map((o) =>
        row(
          o.id,
          documentDisplayText(draft, o),
          "",
          staged(o) + ((byId(draft.object_types, o.type_id)?.display_name || byId(draft.object_types, o.type_id)?.name) ?? ""),
        ),
      );
    case "material_link":
      return draft.material_links.map((l) => {
        const source = byId(draft.material_objects, l.source_id);
        const target = byId(draft.material_objects, l.target_id);
        return row(
          l.id,
          `${source ? documentDisplayText(draft, source) : "?"} → ${target ? documentDisplayText(draft, target) : "?"}`,
          "",
          staged(l) + ((byId(draft.link_types, l.type_id)?.display_name || byId(draft.link_types, l.type_id)?.name) ?? ""),
        );
      });
    case "action":
      return (draft.actions ?? []).map((a) => {
        const target = a.target_type_id ? byId(draft.object_types, a.target_type_id) : undefined;
        const scope = target ? target.display_name || target.name : "全局动作";
        return row(a.id, a.display_name || a.name, a.name, a.description ? `${scope} · ${a.description}` : scope);
      });
    case "value_type":
      // Value types are managed in ValueTypeCatalog rather than ModelResults categories.
      return [];
    default: {
      const exhaustive: never = kind;
      return exhaustive;
    }
  }
}

type Panel = "changes" | "draft" | "graph";

function parsePanelParam(raw: string | null): Panel | null {
  if (raw === "changes" || raw === "proposals") return "changes";
  if (raw === "draft" || raw === "graph") return raw;
  return null;
}

export function ModelResults({
  session,
  unpublished,
  running = false,
  loading = false,
  busy = false,
  canEdit = true,
}: {
  session: ModelingSession | null;
  unpublished?: UnpublishedChangesState;
  running?: boolean;
  /** The selected session has not arrived yet. */
  loading?: boolean;
  busy?: boolean;
  canEdit?: boolean;
}) {
  const [params, setParams] = useSearchParams();
  // Draft rows and graph nodes open in place, like the semantic view.
  const [inspected, setInspected] = useState<ElementRequest | null>(null);
  const navigate = useNavigate();
  const stagedInstanceCount =
    (session?.draft.material_objects.filter((o) => o.state === "staged").length ?? 0) +
    (session?.draft.material_links.filter((l) => l.state === "staged").length ?? 0);
  // Publish availability and tab count use the unfiltered session total (including staged instances).
  const unpublishedCount =
    unpublished?.unfilteredTotal ??
    Math.max(session?.unpublished_change_count ?? 0, session?.base_diff.length ?? 0, stagedInstanceCount);
  const issueCount = unpublished?.publishIssues?.issues.length ?? 0;
  const requested = parsePanelParam(params.get("panel"));
  const [tab, setTabState] = useState<Panel>(
    requested ?? (unpublished && (unpublishedCount > 0 || issueCount > 0) ? "changes" : "draft"),
  );
  const [fresh, setFresh] = useState(0);
  const lastDraft = useRef(session?.draft_sha256);
  const setTab = (next: Panel) => {
    setTabState(next);
    if (next === "draft") setFresh(0);
    setParams(
      (p) => {
        const value = new URLSearchParams(p);
        value.set("panel", next);
        return value;
      },
      { replace: true },
    );
  };
  // Draft writes land directly in the session draft; badge the draft tab when viewing changes.
  useEffect(() => {
    const previous = lastDraft.current;
    lastDraft.current = session?.draft_sha256;
    if (previous !== undefined && session && session.draft_sha256 !== previous && tab === "changes") {
      setFresh((n) => n + 1);
    }
  }, [session, tab]);
  const [kind, setKind] = useState<TargetKind>("object_type");
  const [query, setQuery] = useState("");
  const draft = session?.draft ?? null;
  const diff = useMemo(() => new Map((session?.base_diff ?? []).map((c) => [c.element_id, c])), [session?.base_diff]);
  const issuesByTarget = useMemo(() => {
    const map = new Map<string, DraftIssue[]>();
    for (const issue of unpublished?.publishIssues?.issues ?? []) {
      const targetId = issue.target_id ?? issue.element_id;
      if (!targetId) continue;
      const list = map.get(targetId) ?? [];
      list.push(issue);
      map.set(targetId, list);
    }
    return map;
  }, [unpublished?.publishIssues?.issues]);
  const rows = useMemo(() => {
    if (!draft) return [];
    const deleted: Row[] = (session?.base_diff ?? [])
      .filter((c) => c.change === "deleted" && c.element_kind === kind)
      .map((c) => ({
        id: c.element_id,
        kind,
        name: c.label,
        technical: String((c.before as { name?: string } | null)?.name ?? ""),
        description: "",
        deleted: true,
      }));
    return [...rowsOf(draft, kind), ...deleted];
  }, [draft, kind, session?.base_diff]);
  const normalized = query.trim().toLowerCase();
  const visible = rows.filter(
    (r) => !normalized || [r.name, r.technical, r.description].join(" ").toLowerCase().includes(normalized),
  );
  const count = (k: TargetKind) => (draft ? rowsOf(draft, k).length : 0);
  const warnings = session?.result_warnings ?? [];
  const graph = draft ? (session?.graph?.nodes.length ? (session.graph as TypeGraph) : draftGraph(draft)) : null;
  const canPublish = !!session && !session.abandoned_at && (unpublishedCount > 0 || session.base_diff.length > 0) && !running && !busy;
  const publish = (
    <span className="inline-flex shrink-0 items-center gap-2">
      {unpublishedCount > 0 && (
        <Text type="secondary" className="whitespace-nowrap text-xs">
          {unpublishedCount} 项待发布
        </Text>
      )}
      <Tooltip title={canPublish ? undefined : running || busy ? "建模完成后再发布" : "形成草稿修改后可发布"}>
        <Button
          size="small"
          type="primary"
          className="shrink-0"
          icon={<Rocket size={14} />}
          disabled={!canPublish}
          onClick={() => {
            if (session) navigate("../delivery?session=" + session.id);
          }}
        >
          发布本体
        </Button>
      </Tooltip>
    </span>
  );
  return (
    <aside className="flex min-h-0 flex-1 flex-col gap-2 overflow-hidden">
      {warnings.map((text) => (
        <Alert key={text} type="warning" showIcon message={text} />
      ))}
      <ResultPanel fill>
        <Tabs
          renderTabBar={(props, DefaultTabBar) => <PanelToolbar tabBar={<DefaultTabBar {...props} />} />}
          activeKey={tab}
          onChange={(key) => setTab(key as Panel)}
          className="review-tabs min-h-0 flex-1"
          items={[
            ...(unpublished
              ? [
                  {
                    key: "changes",
                    label: (
                      <span className="inline-flex items-center gap-2">
                        未发布修改
                        {issueCount > 0 ? (
                          <StatusMark state="partial" label={unpublishedCount > 0 ? unpublishedCount : issueCount} />
                        ) : unpublishedCount > 0 ? (
                          <StatusMark state="info" label={unpublishedCount} />
                        ) : null}
                      </span>
                    ),
                    children: (
                      <UnpublishedChangesPanel
                        session={session}
                        unpublished={unpublished}
                        running={running}
                        loading={loading}
                        canEdit={canEdit}
                        onInspect={
                          session
                            ? (targetKind, targetId) => {
                                if (targetKind === "value_type") {
                                  navigate(
                                    `../objects?catalogTab=values&session=${encodeURIComponent(session.id)}`,
                                  );
                                  return;
                                }
                                setInspected({ kind: targetKind, id: targetId, sessionId: session.id });
                              }
                            : undefined
                        }
                      />
                    ),
                  },
                ]
              : []),
            {
              key: "draft",
              label: (
                <span className="inline-flex items-center gap-2">
                  本体草稿 {fresh > 0 && <StatusMark state="mapped" label={`+${fresh}`} />}
                </span>
              ),
              children: (
                <div className="flex h-full min-h-0 flex-col">
                  <div className="flex shrink-0 flex-col gap-3 border-b border-rule p-4">
                    <ElementCategoryTiles label="模型分类" count={count} selected={kind} onSelect={(next) => next && setKind(next)} />
                    <div className="flex min-w-0 items-center gap-2">
                      <Input.Search
                        allowClear
                        size="small"
                        aria-label="搜索模型"
                        placeholder="搜索名称、英文标识、描述"
                        className="min-w-0 flex-1"
                        value={query}
                        onChange={(event) => setQuery(event.target.value)}
                      />
                      {canEdit && publish}
                    </div>
                  </div>
                  <div className="min-h-0 flex-1 overflow-auto">
                    <Table
                      size="small"
                      rowKey="id"
                      pagination={visible.length > 50 ? { pageSize: 50, size: "small" } : false}
                      dataSource={visible}
                      locale={{ emptyText: <Empty description={query ? "没有匹配的模型" : draft ? "暂无此类模型" : "暂无构建结果"} /> }}
                      columns={[
                        {
                          title: "名称",
                          key: "name",
                          render: (_, r) => {
                            const rowIssues = issuesByTarget.get(r.id) ?? [];
                            return (
                              <div className={`flex flex-col ${r.deleted ? "line-through opacity-60" : ""}`}>
                                <span className="inline-flex flex-wrap items-center gap-1.5">
                                  {session && !r.deleted ? (
                                    <Button
                                      type="link"
                                      size="small"
                                      className="h-auto self-start p-0"
                                      onClick={() => setInspected({ kind: r.kind, id: r.id, sessionId: session.id })}
                                    >
                                      {r.name || "未命名"}
                                    </Button>
                                  ) : (
                                    <span>{r.name}</span>
                                  )}
                                  {r.kind === "action" && <ActionDefinitionTag />}
                                  {rowIssues.length > 0 && (
                                    <Tooltip
                                      title={
                                        <ul className="m-0 pl-4">
                                          {rowIssues.map((issue, idx) => (
                                            <li key={`${issue.code}:${idx}`}>{issue.message}</li>
                                          ))}
                                        </ul>
                                      }
                                    >
                                      <StatusMark state="partial" label="待完善" />
                                    </Tooltip>
                                  )}
                                </span>
                                {r.technical && <code className="text-xs text-muted">{r.technical}</code>}
                              </div>
                            );
                          },
                        },
                        {
                          title: "说明",
                          key: "description",
                          // Two lines keep rows compact in the narrow results column; hover shows the rest.
                          render: (_, r) =>
                            r.description ? (
                              <Typography.Paragraph
                                type="secondary"
                                className="m-0 text-xs"
                                ellipsis={{ rows: 2, tooltip: r.description }}
                              >
                                {r.description}
                              </Typography.Paragraph>
                            ) : (
                              <Text type="secondary" className="text-xs">
                                —
                              </Text>
                            ),
                        },
                        {
                          title: "",
                          key: "change",
                          width: 72,
                          render: (_, r) => {
                            const change = r.deleted ? "deleted" : diff.get(r.id)?.change;
                            return change ? (
                              <StatusMark state={CHANGE[change].state} label={CHANGE[change].text} />
                            ) : null;
                          },
                        },
                      ]}
                    />
                  </div>
                  {session && (
                    <Text type="secondary" className="border-t border-rule bg-surface-raised px-4 py-2 text-xs">
                      本会话的修改 · 基于{session.base_version_id ? "已发布版本" : "空白模型"} · 发布前在发布页预览合并结果
                    </Text>
                  )}
                </div>
              ),
            },
            {
              key: "graph",
              label: "语义图谱",
              children: (
                <div className="relative h-full min-h-review-graph overflow-hidden">
                  {graph?.nodes.length ? (
                    <OntologyGraph
                      graph={graph}
                      query=""
                      onSelect={(selected) => {
                        if (!selected || !session) return;
                        if (selected.category === "node")
                          setInspected({ kind: "object_type", id: selected.item.id, sessionId: session.id, tab: "properties" });
                        else if (selected.item.kind === "link_type")
                          setInspected({ kind: "link_type", id: selected.item.link_type_id ?? selected.item.id, sessionId: session.id });
                      }}
                    />
                  ) : (
                    <Empty className="m-0 p-6" description="暂无构建结果" />
                  )}
                </div>
              ),
            },
          ]}
        />
      </ResultPanel>
      {inspected && <ElementModal request={inspected} onChange={setInspected} onClose={() => setInspected(null)} />}
    </aside>
  );
}
