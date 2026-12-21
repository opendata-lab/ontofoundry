import { ProTable, type ProColumns } from "@ant-design/pro-components";
import { Button, Empty, Input, Select, Tag, Tooltip, Typography } from "antd";
import { Box, Download, GitBranch, Plus, RefreshCw, Rocket, Search, Sigma, Upload, Zap } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api, modelingApi } from "../api/client";
import type { CatalogItem, CatalogPage, VersionSummary } from "../api/types";
import { ErrorSurface, LoadingSurface } from "../components/AsyncState";
import { CatalogQuickViewDrawer, type CatalogQuickViewItem } from "../components/CatalogQuickViewDrawer";
import { ActionDefinitionTag } from "../components/elements/ActionPanel";
import { ExportDialog } from "../components/ExportDialog";
import { ImportDialog } from "../components/ImportDialog";
import { PageBody, PageTabs, Panel, StatusMark } from "../components/layout";
import { useElementDetail } from "../hooks/useElementDetail";
import { useErrorMessage } from "../hooks/useErrorMessage";
import { usePageActive, usePageTab } from "../hooks/usePageTab";
import { usePersonalSession } from "../hooks/usePersonalSession";
import { useWorkspaceContext } from "../hooks/useWorkspaceContext";
import { useWorkspacePermissions } from "../hooks/useWorkspacePermissions";
import { MULTIPLICITY } from "../lib/coreModel";
import {
  CATALOG_RESOURCE_KINDS,
  CATALOG_TAB_COLLECTIONS,
  CATALOG_TAB_LABELS,
  type CatalogTab as Tab,
} from "../lib/elementKinds";
import { isForwardReading } from "../lib/linkReadings";
import { METRIC_KINDS } from "../lib/metricEditing";

const LABELS = CATALOG_TAB_LABELS;
const KINDS = CATALOG_RESOURCE_KINDS;
const COUNT = CATALOG_TAB_COLLECTIONS;
const { Text } = Typography;

function formatPublishedReading(item: CatalogItem): string {
  const source = item.source_role_name || item.source?.display_name || item.source?.name || "未指定";
  const target = item.target_role_name || item.target?.display_name || item.target?.name || "未指定";
  const reading = item.verbalizes?.find(isForwardReading);
  return reading ? reading.replaceAll("{source}", source).replaceAll("{target}", target) : `${source} → ${target}`;
}

/** Published directories never acquire a complete editable definition baseline. */
export function PublishedTypeCatalogPage({ initialKind }: { initialKind: "object_type" | "link_type" }) {
  const { workspace, refresh } = useWorkspaceContext();
  const { canEdit } = useWorkspacePermissions();
  const [params, setParams] = useSearchParams();
  const key = params.get("catalogTab");
  const tab: Exclude<Tab, "values"> =
    key === "relations" || key === "metrics" || key === "datasets" || key === "actions"
      ? key
      : initialKind === "link_type"
        ? "relations"
        : "entities";
  const kind = KINDS[tab];
  const [versionId, setVersionId] = useState(workspace.version_id);
  const [result, setResult] = useState<CatalogPage | null>(null);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [tag, setTag] = useState<string>();
  const [page, setPage] = useState(1);
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [attempt, setAttempt] = useState(0);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  const [versions, setVersions] = useState<VersionSummary[]>([]);
  const [exporting, setExporting] = useState(false);
  const [maxFileMb, setMaxFileMb] = useState<number>();
  const [actionError, setActionError] = useState("");
  useErrorMessage(actionError);
  const detail = useElementDetail();
  const navigate = useNavigate();
  const active = usePageActive();
  const personalSession = usePersonalSession(workspace.id, canEdit && active, attempt);
  usePageTab({ title: "本体对象" });

  useEffect(() => {
    if (!active || !versionId) return;
    let live = true;
    const timer = window.setTimeout(() => {
      api.catalog(workspace.id, { version_id: versionId, kind, q: query, tag, limit: 20, cursor: cursors[page - 1] })
        .then((value) => { if (live) { setResult(value); setError(""); } })
        .catch((problem: Error) => { if (live) setError(problem.message); });
    }, query ? 200 : 0);
    return () => { live = false; window.clearTimeout(timer); };
  }, [active, workspace.id, versionId, kind, query, tag, page, cursors, attempt]);

  useEffect(() => {
    if (!active || !importOpen || !canEdit) return;
    let live = true;
    modelingApi.capabilities(workspace.id)
      .then((value) => { if (live) setMaxFileMb(value.max_file_mb); })
      .catch(() => undefined);
    return () => { live = false; };
  }, [active, importOpen, workspace.id, canEdit]);

  const reset = () => {
    setPage(1);
    setCursors([undefined]);
  };
  const reload = async () => {
    try {
      const current = await api.workspace(workspace.id);
      setVersionId(current.version_id);
      reset();
      setAttempt((n) => n + 1);
      refresh();
    } catch (problem) {
      setActionError(problem instanceof Error ? problem.message : "读取版本失败");
    }
  };
  const openExport = async () => {
    setExporting(true);
    try {
      const value = await api.versions(workspace.id);
      setVersions(value.items);
      setExportOpen(true);
    } catch (problem) {
      setActionError(problem instanceof Error ? problem.message : "读取发布版本失败");
    } finally {
      setExporting(false);
    }
  };

  if (error) return <ErrorSurface message={error} retry={() => setAttempt((n) => n + 1)} />;
  if (versionId && !result) return <LoadingSurface label="正在读取本体目录…" />;

  const items = result?.items ?? [];
  const Icon = tab === "entities" ? Box : tab === "metrics" ? Sigma : tab === "actions" ? Zap : GitBranch;
  const dash = <Text type="secondary">—</Text>;
  const itemHref = (item: CatalogItem, mode?: "edit") =>
    detail.href({
      kind,
      id: item.id,
      tab: tab === "entities" ? "properties" : "basic",
      mode,
      sessionId: null,
      versionId: versionId ?? undefined,
    });

  const tagCell = (item: CatalogItem) =>
    item.tags.length
      ? <span className="flex flex-wrap gap-1">{item.tags.map((label) => <Tag key={label} className="m-0">{label}</Tag>)}</span>
      : dash;

  const columns: ProColumns<CatalogItem>[] = [
    {
      title: "名称",
      key: "name",
      render: (_, item) => (
        <span className="inline-flex items-center gap-2 whitespace-nowrap">
          <Link
            to={itemHref(item)}
            onClick={(event) => event.stopPropagation()}
            className="inline-flex items-center gap-2 font-medium whitespace-nowrap"
          >
            <Icon
              size={14}
              className={tab === "entities" ? "flex-none text-object" : tab === "metrics" || tab === "actions" ? "flex-none text-accent" : "flex-none text-relation"}
            />
            {item.display_name || item.name}
          </Link>
          {tab === "actions" && <ActionDefinitionTag />}
        </span>
      ),
    },
    {
      title: "英文标识",
      key: "identifier",
      render: (_, item) => <code className="text-xs whitespace-nowrap">{item.name}</code>,
    },
  ];

  if (tab === "entities") {
    columns.push(
      { title: "继承自", key: "extends", render: (_, item) => item.parent ? <span className="whitespace-nowrap">{item.parent.display_name || item.parent.name}</span> : dash },
      { title: "标签", key: "tags", render: (_, item) => tagCell(item) },
      { title: "属性", key: "properties", dataIndex: "property_count", align: "right", render: (_, item) => <span className="tabular-nums">{item.property_count ?? 0}</span> },
      { title: "关系", key: "links", dataIndex: "link_count", align: "right", render: (_, item) => <span className="tabular-nums">{item.link_count ?? 0}</span> },
      { title: "数据映射", key: "mapping", render: (_, item) => <StatusMark state={item.mapping_state ?? "unmapped"} label={item.mapping_label ?? "未绑定数据集"} className="whitespace-nowrap" /> },
      { title: "文档实例", key: "instances", align: "right", render: (_, item) => <span className="tabular-nums">{item.document_instance_count ?? dash}</span> },
    );
  } else if (tab === "relations") {
    columns.push(
      { title: "关系含义", key: "reading", render: (_, item) => formatPublishedReading(item) },
      { title: "基数", key: "multiplicity", render: (_, item) => item.multiplicity ? MULTIPLICITY[item.multiplicity] : dash },
      { title: "标签", key: "tags", render: (_, item) => tagCell(item) },
    );
  } else if (tab === "metrics") {
    columns.push(
      { title: "类型", key: "kind", render: (_, item) => item.metric_kind ? METRIC_KINDS[item.metric_kind] : dash },
      { title: "数据集", key: "dataset", render: (_, item) => item.dataset_name ?? "未指定" },
    );
  } else if (tab === "actions") {
    columns.push(
      {
        title: "作用对象",
        key: "target",
        render: (_, item) => item.target
          ? (
            <Link
              to={detail.href({ kind: "object_type", id: item.target.id, sessionId: null, versionId: versionId ?? undefined })}
              onClick={(event) => event.stopPropagation()}
              className="whitespace-nowrap"
            >
              {item.target.display_name || item.target.name}
            </Link>
          )
          : <Tag className="m-0">全局动作</Tag>,
      },
      { title: "参数", key: "parameters", align: "right", render: (_, item) => <span className="tabular-nums">{item.parameter_count ?? 0}</span> },
      { title: "效果", key: "effects", align: "right", render: (_, item) => <span className="tabular-nums">{item.effect_count ?? 0}</span> },
      { title: "标签", key: "tags", render: (_, item) => tagCell(item) },
    );
  } else {
    columns.push(
      { title: "来源", key: "source", render: (_, item) => item.source_kind === "query" ? "表达式" : "数据表" },
      { title: "列", key: "columns", align: "right", render: (_, item) => <span className="tabular-nums">{item.column_count ?? "未探测"}</span> },
    );
  }

  columns.push({
    title: "描述",
    key: "description",
    render: (_, item) => item.description
      ? <Tooltip title={item.description} placement="topLeft"><Text type="secondary" className="block max-w-sm truncate text-xs">{item.description}</Text></Tooltip>
      : dash,
  });

  const selectedRecord = items.find((item) => item.id === selectedId) ?? null;
  const quickViewItem: CatalogQuickViewItem | null = selectedRecord
    ? {
        id: selectedRecord.id,
        kind,
        name: selectedRecord.name,
        displayName: selectedRecord.display_name || selectedRecord.name,
        description: selectedRecord.description,
        tags: selectedRecord.tags,
        parentName: selectedRecord.parent ? selectedRecord.parent.display_name || selectedRecord.parent.name : null,
        propertyCount: selectedRecord.property_count,
        linkCount: selectedRecord.link_count,
        documentInstanceCount: selectedRecord.document_instance_count,
        mappingState: selectedRecord.mapping_state ?? "unmapped",
        mappingLabel: selectedRecord.mapping_label ?? "未绑定数据集",
        reading: tab === "relations" ? formatPublishedReading(selectedRecord) : undefined,
        multiplicity: selectedRecord.multiplicity ? MULTIPLICITY[selectedRecord.multiplicity] : undefined,
        metricKind: selectedRecord.metric_kind ? METRIC_KINDS[selectedRecord.metric_kind] : undefined,
        datasetName: selectedRecord.dataset_name,
        sourceKind: selectedRecord.source_kind,
        columnCount: selectedRecord.column_count,
        targetName: selectedRecord.target ? selectedRecord.target.display_name || selectedRecord.target.name : null,
        parameterCount: selectedRecord.parameter_count,
        effectCount: selectedRecord.effect_count,
      }
    : null;

  return (
    <div className="flex h-full min-h-0 flex-col bg-canvas">
      <PageTabs
        title="本体对象"
        actions={
          <>
            <Button icon={<RefreshCw className="size-icon-sm" />} onClick={() => void reload()}>刷新</Button>
            {canEdit && (
              <>
                <Button icon={<Upload className="size-icon-sm" />} onClick={() => setImportOpen(true)}>导入</Button>
                <Button icon={<Download className="size-icon-sm" />} disabled={!versionId} loading={exporting} onClick={() => void openExport()}>导出</Button>
                {personalSession && personalSession.unpublished_change_count > 0 && (
                  <Text type="secondary" className="whitespace-nowrap text-xs">
                    {personalSession.unpublished_change_count} 项待发布
                  </Text>
                )}
                <Link to={personalSession && personalSession.unpublished_change_count > 0 ? `../delivery?session=${personalSession.id}` : "../delivery"}>
                  <Button type="primary" icon={<Rocket className="size-icon-sm" />}>发布</Button>
                </Link>
              </>
            )}
          </>
        }
        activeKey={tab}
        onChange={(next) => {
          setQuery("");
          setTag(undefined);
          setSelectedId(null);
          setDrawerOpen(false);
          reset();
          setParams((current) => {
            const value = new URLSearchParams(current);
            value.set("catalogTab", next);
            return value;
          }, { replace: true });
        }}
        items={(Object.keys(LABELS) as Tab[]).map((tabKey) => ({
          key: tabKey,
          label: `${LABELS[tabKey]} ${result?.counts[COUNT[tabKey]] ?? 0}`,
          children: tabKey !== tab ? null : (
            <PageBody>
              <div className={`of-catalog-quick-host ${drawerOpen ? "of-catalog-quick-host-open" : ""}`}>
                <Panel>
                  <ProTable<CatalogItem>
                    rowKey="id"
                    className="of-pro-table of-pro-table-selectable"
                    cardProps={false}
                    search={false}
                    defaultSize="middle"
                    columns={columns}
                    dataSource={items}
                    scroll={drawerOpen ? { x: "max-content" } : undefined}
                  toolbar={{
                    search: (
                      <div className="flex flex-wrap items-center gap-2">
                        <Input
                          type="search"
                          prefix={<Search size={14} />}
                          allowClear
                          aria-label="搜索目录"
                          placeholder="按名称、英文标识或说明筛选…"
                          className="w-catalog-search"
                          value={query}
                          onChange={(event) => {
                            setQuery(event.target.value);
                            reset();
                          }}
                        />
                        {(tab === "entities" || tab === "relations" || tab === "actions") && (
                          <Select
                            aria-label="标签筛选"
                            allowClear
                            placeholder="按标签筛选"
                            className="w-40"
                            value={tag}
                            options={(result?.tags ?? []).map((label) => ({ value: label, label }))}
                            onChange={(value) => {
                              setTag(value);
                              reset();
                            }}
                          />
                        )}
                      </div>
                    ),
                  }}
                  toolBarRender={() =>
                    canEdit && tab !== "actions"
                      ? [
                          <Button
                            key="create"
                            type="primary"
                            icon={<Plus size={15} />}
                            onClick={() => detail.open({ kind, id: "new", mode: "edit", sessionId: null })}
                          >
                            新建{LABELS[tab]}
                          </Button>,
                        ]
                      : []
                  }
                  options={{
                    reload: () => void reload(),
                    density: true,
                    setting: true,
                  }}
                  rowClassName={(record) => (drawerOpen && record.id === selectedId ? "of-table-row-selected" : "")}
                  onRow={(record) => ({
                    onClick: () => {
                      setSelectedId(record.id);
                      setDrawerOpen(true);
                    },
                  })}
                  pagination={
                    (result?.total ?? 0) > 20
                      ? {
                          simple: { readOnly: true },
                          current: page,
                          pageSize: 20,
                          total: result?.total,
                          showSizeChanger: false,
                          showQuickJumper: false,
                          onChange: (next) => {
                            if (next === page + 1 && result?.next_cursor) {
                              setCursors((value) => [...value.slice(0, page), result.next_cursor!]);
                              setPage(next);
                            } else if (cursors[next - 1] !== undefined || next === 1) {
                              setPage(next);
                            }
                          },
                        }
                      : false
                  }
                  locale={{
                    emptyText: (
                      <Empty
                        description={
                          query || tag
                            ? "没有匹配的定义"
                            : canEdit
                              ? `还没有${LABELS[tab]}定义`
                              : "暂无已发布定义"
                        }
                      />
                    ),
                  }}
                  />
                </Panel>
                <CatalogQuickViewDrawer
                  open={drawerOpen}
                  item={quickViewItem}
                  workspaceId={workspace.id}
                  versionId={versionId}
                  canEdit={canEdit}
                  detailHref={selectedRecord ? itemHref(selectedRecord) : ""}
                  editHref={selectedRecord ? itemHref(selectedRecord, "edit") : ""}
                  onClose={() => setDrawerOpen(false)}
                  onNavigate={(href) => {
                    setDrawerOpen(false);
                    navigate(href);
                  }}
                />
              </div>
            </PageBody>
          ),
        }))}
      />

      {canEdit && (
        <>
          <ImportDialog
            open={active && importOpen}
            workspaceId={workspace.id}
            maxFileMb={maxFileMb}
            onClose={() => setImportOpen(false)}
            onConfirmed={(value) => {
              setImportOpen(false);
              navigate(`../builder?session=${value.session_id}`);
            }}
          />
          <ExportDialog
            open={active && exportOpen}
            workspaceId={workspace.id}
            versions={versions}
            initialVersionId={versionId ?? undefined}
            onClose={() => setExportOpen(false)}
          />
        </>
      )}
    </div>
  );
}
