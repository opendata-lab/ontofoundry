import { ProTable, type ProColumns } from "@ant-design/pro-components";
import { Alert, App, Button, Empty, Input, Popconfirm, Select, Tooltip, Typography } from "antd";
import { ArrowDownWideNarrow, ArrowUpNarrowWide, Search, Trash2 } from "lucide-react";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { catalogApi } from "../api/client";
import type { DataConnection } from "../api/types";
import { usePageActive } from "../hooks/usePageTab";
import { elementHref } from "../lib/elementInspector";
import { loadSchemaAssets, syncTime, type SchemaAssets } from "../lib/metadataSync";
import { Panel, StatusMark } from "./layout";
import { TableDetailDialog } from "./TableDetailDialog";
import { TableDetailPane, type SyncedTableRow } from "./TableDetailPane";

const { Text } = Typography;

export type SyncedTableSummary = {
  total: number;
  changed: number;
  missing: number;
};

export function TableSyncPanel({
  workspaceId,
  versionId,
  initialConnection,
  initialSchema = "",
  refreshKey = 0,
  onConnectionChange,
  onSummaryChange,
  actions,
  canManage = false,
}: {
  workspaceId: string;
  versionId?: string | null;
  initialConnection?: string;
  initialSchema?: string;
  refreshKey?: number;
  onConnectionChange?: (id: string) => void;
  onSummaryChange?: (summary: SyncedTableSummary) => void;
  /** Optional toolbar actions when rendered outside a PageTabs header. */
  actions?: ReactNode;
  /** Members who may sync may also remove a table from the registered catalog. */
  canManage?: boolean;
}) {
  const { message } = App.useApp();
  const [reload, setReload] = useState(0);
  const active = usePageActive();
  const [connections, setConnections] = useState<DataConnection[]>([]);
  const [connectionId, setConnectionId] = useState(initialConnection ?? "");
  const [schema, setSchema] = useState(initialSchema);
  const [groups, setGroups] = useState<SchemaAssets[]>([]);
  const [search, setSearch] = useState("");
  const [sort, setSort] = useState("name");
  const [direction, setDirection] = useState("asc");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [detail, setDetail] = useState<SyncedTableRow | null>(null);

  useEffect(() => {
    let live = true;
    catalogApi.connections(workspaceId)
      .then(({ items }) => {
        if (live) {
          setConnections(items);
          setConnectionId((id) => id || items[0]?.id || "");
        }
      })
      .catch((e: Error) => { if (live) setError(e.message); });
    return () => { live = false; };
  }, [workspaceId]);

  useEffect(() => {
    onConnectionChange?.(connectionId);
  }, [connectionId, onConnectionChange]);

  useEffect(() => {
    if (!connectionId || !active) return;
    let live = true;
    setLoading(true);
    setError("");
    setGroups([]);
    loadSchemaAssets(workspaceId, connectionId)
      .then((value) => {
        if (live) {
          setGroups(value);
          setSchema((current) => (value.some((g) => g.schema === current) ? current : ""));
        }
      })
      .catch((e: Error) => { if (live) setError(e.message); })
      .finally(() => { if (live) setLoading(false); });
    return () => { live = false; };
  }, [workspaceId, connectionId, refreshKey, active, reload]);

  const remove = async (table: SyncedTableRow) => {
    try {
      await catalogApi.deleteTable(workspaceId, connectionId, table.schema, table.name);
      void message.success(`已移除 ${table.schema}.${table.name} 的登记`);
      setReload((n) => n + 1);
    } catch (e) {
      void message.error(e instanceof Error ? e.message : "删除失败");
    }
  };

  const allRows = useMemo<SyncedTableRow[]>(() =>
    groups.flatMap((g) => {
      const changesByTable = new Map<string, SchemaAssets["assets"]["changes"]>();
      for (const change of g.assets.changes ?? []) {
        const list = changesByTable.get(change.table) ?? [];
        list.push(change);
        changesByTable.set(change.table, list);
      }
      return g.assets.items.map((t) => {
        const tableChanges = changesByTable.get(t.name) ?? [];
        const status: SyncedTableRow["status"] = t.missing
          ? "missing"
          : tableChanges.length > 0
            ? "changed"
            : "registered";
        return {
          ...t,
          schema: g.schema,
          tableKey: JSON.stringify([g.schema, t.name]),
          changes: tableChanges,
          status,
        };
      });
    }),
  [groups]);

  useEffect(() => {
    onSummaryChange?.({
      total: allRows.length,
      changed: allRows.filter((r) => r.status === "changed").length,
      missing: allRows.filter((r) => r.status === "missing").length,
    });
  }, [allRows, onSummaryChange]);

  const rows = useMemo(
    () =>
      allRows
        .filter((t) => !schema || t.schema === schema)
        .filter((t) => `${t.name} ${t.comment ?? ""}`.toLowerCase().includes(search.toLowerCase()))
        .sort((a, b) => {
          const difference =
            sort === "columns"
              ? a.columns.length - b.columns.length
              : sort === "time"
                ? (Date.parse(a.observed_at ?? "") || 0) - (Date.parse(b.observed_at ?? "") || 0)
                : a.name.localeCompare(b.name);
          return (difference || a.schema.localeCompare(b.schema) || a.name.localeCompare(b.name)) * (direction === "asc" ? 1 : -1);
        }),
    [allRows, schema, search, sort, direction],
  );

  const selectedTable = useMemo(
    () => rows.find((r) => r.tableKey === selectedKey) ?? rows[0] ?? null,
    [rows, selectedKey],
  );
  const activeConnection = useMemo(
    () => connections.find((c) => c.id === connectionId),
    [connections, connectionId],
  );
  const latest = groups.map((g) => g.assets.observed_at).filter((t): t is string => !!t).sort().at(-1);

  const columns: ProColumns<SyncedTableRow>[] = [
    {
      title: "表名",
      key: "name",
      render: (_, t) => (
        <Button
          type="link"
          size="small"
          className="h-auto p-0 font-mono font-semibold"
          onClick={(event) => {
            event.stopPropagation();
            setSelectedKey(t.tableKey);
            setDetail(t);
          }}
        >
          {t.name}
        </Button>
      ),
    },
    {
      title: "库",
      dataIndex: "schema",
      render: (_, t) => <span className="font-mono text-xs text-ink-secondary">{t.schema}</span>,
    },
    {
      title: "列数",
      key: "columns",
      align: "right",
      render: (_, t) => <span className="tabular-nums">{t.columns.length}</span>,
    },
    {
      title: "最近同步",
      key: "time",
      render: (_, t) => <Text type="secondary" className="text-xs whitespace-nowrap tabular-nums">{syncTime(t.observed_at)}</Text>,
    },
    {
      title: "被引用数据集",
      key: "datasets",
      ellipsis: true,
      render: (_, t) =>
        t.datasets.length > 0 ? (
          <span className="inline-flex items-center gap-1 whitespace-nowrap">
            <a
              href={elementHref(workspaceId, {
                kind: "dataset",
                id: t.datasets[0].id,
                sessionId: null,
                versionId: versionId ?? undefined,
              })}
              onClick={(event) => event.stopPropagation()}
              className="text-xs text-accent hover:underline"
            >
              {t.datasets[0].display_name || t.datasets[0].name}
            </a>
            {t.datasets.length > 1 && (
              <Text type="secondary" className="text-2xs">+{t.datasets.length - 1}</Text>
            )}
          </span>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
    {
      title: "状态",
      key: "state",
      render: (_, t) =>
        t.status === "missing" ? (
          <Tooltip title="当前不可见或不存在">
            <StatusMark state="error" label="已消失" className="whitespace-nowrap" />
          </Tooltip>
        ) : t.status === "changed" ? (
          <StatusMark state="partial" label="结构变化" className="whitespace-nowrap" />
        ) : (
          <StatusMark state="mapped" label="已登记" className="whitespace-nowrap" />
        ),
    },
    {
      title: "说明",
      dataIndex: "comment",
      ellipsis: true,
      render: (_, t) =>
        t.comment ? (
          <Tooltip title={t.comment} placement="topLeft">
            <Text type="secondary" className="block max-w-44 truncate text-xs">{t.comment}</Text>
          </Tooltip>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
    ...(canManage
      ? [
          {
            title: "",
            key: "actions",
            width: 48,
            render: (_: unknown, t: SyncedTableRow) => (
              <span onClick={(event) => event.stopPropagation()}>
                <Popconfirm
                  title={`移除 ${t.schema}.${t.name} 的登记？`}
                  description={`${t.datasets.length ? `${t.datasets.length} 个数据集引用这张表，移除后它们会显示“表未同步”。` : ""}只移除平台中的登记，业务库中的表不受影响；需要时可重新同步。`}
                  okText="移除"
                  okButtonProps={{ danger: true }}
                  cancelText="取消"
                  onConfirm={() => remove(t)}
                >
                  <Button type="text" size="small" aria-label={`移除 ${t.name}`} icon={<Trash2 size={14} />} />
                </Popconfirm>
              </span>
            ),
          },
        ]
      : []),
  ];

  const tablePanel = (
    <Panel footer={`共 ${rows.length} 张同步表 · 最近同步 ${syncTime(latest)}`}>
      {error && (
        <div className="px-4 pt-3">
          <Alert type="error" showIcon title={error} />
        </div>
      )}
      <ProTable<SyncedTableRow>
        rowKey="tableKey"
        className="of-pro-table of-pro-table-selectable"
        cardProps={false}
        search={false}
        defaultSize="middle"
        columns={columns}
        dataSource={rows}
        loading={loading}
        scroll={{ x: "max-content" }}
        toolbar={{
          search: (
            <div className="flex flex-wrap items-center gap-2">
              {actions}
              <Select
                aria-label="数据连接"
                className="w-tables-filter"
                placeholder="选择数据连接"
                value={connectionId || undefined}
                options={connections.map((c) => ({ value: c.id, label: c.name }))}
                onChange={(id) => {
                  setConnectionId(id);
                  setSchema("");
                  setSelectedKey(null);
                }}
              />
              <Select
                aria-label="库"
                className="w-tables-filter"
                value={schema}
                onChange={setSchema}
                options={[
                  { value: "", label: `全部库 · ${groups.reduce((n, g) => n + g.assets.items.length, 0)} 张` },
                  ...groups.map((g) => ({ value: g.schema, label: `${g.schema} · ${g.assets.items.length} 张` })),
                ]}
              />
              <Input
                type="search"
                allowClear
                prefix={<Search size={14} />}
                className="w-tables-search"
                aria-label="搜索表名或注释"
                placeholder="搜索表名或注释…"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
              />
            </div>
          ),
        }}
        toolBarRender={() => [
          <Select
            key="sort"
            aria-label="排序字段"
            className="w-24"
            value={sort}
            onChange={setSort}
            options={[
              { value: "name", label: "按表名" },
              { value: "time", label: "按同步时间" },
              { value: "columns", label: "按列数" },
            ]}
          />,
          <Tooltip key="direction" title={direction === "asc" ? "升序" : "降序"}>
            <Button
              aria-label={direction === "asc" ? "升序" : "降序"}
              icon={direction === "asc" ? <ArrowUpNarrowWide size={14} /> : <ArrowDownWideNarrow size={14} />}
              onClick={() => setDirection((d) => (d === "asc" ? "desc" : "asc"))}
            />
          </Tooltip>,
        ]}
        options={{
          reload: () => setReload((n) => n + 1),
          density: true,
          setting: true,
        }}
        rowClassName={(record) => (selectedTable?.tableKey === record.tableKey ? "of-table-row-selected" : "")}
        onRow={(record) => ({
          onClick: () => setSelectedKey(record.tableKey),
        })}
        pagination={rows.length > 20 ? { pageSize: 20, showSizeChanger: false, size: "small" } : false}
        locale={{
          emptyText: (
            <Empty
              description={search ? "没有匹配的数据表" : "还没有已登记数据表，请点击同步数据表"}
            />
          ),
        }}
      />
    </Panel>
  );

  return (
    <>
      <div className="of-tables-split-host">
        {selectedTable ? (
          <div className="of-tables-split">
            {tablePanel}
            <TableDetailPane
              workspaceId={workspaceId}
              versionId={versionId}
              connection={activeConnection}
              table={selectedTable}
              onOpenFullDetail={setDetail}
            />
          </div>
        ) : (
          tablePanel
        )}
      </div>
      {detail && (
        <TableDetailDialog
          workspaceId={workspaceId}
          connectionId={connectionId}
          schema={detail.schema}
          table={detail}
          onClose={() => setDetail(null)}
        />
      )}
    </>
  );
}
