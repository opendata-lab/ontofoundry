import { ProDescriptions } from "@ant-design/pro-components";
import { Alert, Button, Typography } from "antd";
import { ExternalLink } from "lucide-react";
import type { AssetTable, DataConnection, SchemaChange } from "../api/types";
import { elementHref } from "../lib/elementInspector";
import { syncTime } from "../lib/metadataSync";
import { Panel, StatusMark } from "./layout";

const { Text } = Typography;

const CHANGE_LABEL: Record<SchemaChange["kind"], string> = {
  added: "新增",
  removed: "消失",
  changed: "修改",
};

const CONNECTION_KIND_LABELS: Record<DataConnection["kind"], string> = {
  postgresql: "PostgreSQL",
  mysql: "MySQL",
  doris: "Apache Doris",
};

export type SyncedTableRow = AssetTable & {
  schema: string;
  tableKey: string;
  changes: SchemaChange[];
  status: "registered" | "changed" | "missing";
};

function describeChanges(changes: SchemaChange[]): string {
  const parts = changes.slice(0, 3).map((change) =>
    change.column ? `列 ${change.column} ${CHANGE_LABEL[change.kind]}` : `表结构${CHANGE_LABEL[change.kind]}`,
  );
  return changes.length > 3 ? `${parts.join("，")} 等 ${changes.length} 处变化` : parts.join("，");
}

/** Right-side inspector pane for the selected synced physical table. */
export function TableDetailPane({
  workspaceId,
  versionId,
  connection,
  table,
  onOpenFullDetail,
}: {
  workspaceId: string;
  versionId?: string | null;
  connection?: DataConnection;
  table: SyncedTableRow;
  onOpenFullDetail: (table: SyncedTableRow) => void;
}) {
  const pkColumns = table.primary_key?.length
    ? table.primary_key
    : table.columns.filter((col) => col.primary_key).map((col) => col.name);
  const changeByColumn = new Map<string, SchemaChange["kind"]>();
  for (const change of table.changes) {
    if (change.column) changeByColumn.set(change.column, change.kind);
  }
  const statusMark =
    table.status === "missing"
      ? <StatusMark state="error" label="已消失" />
      : table.status === "changed"
        ? <StatusMark state="partial" label="结构变化" />
        : <StatusMark state="mapped" label="已登记" />;

  return (
    <Panel className="of-tables-detail-pane">
      <div className="flex items-start justify-between gap-2 border-b border-rule-soft px-4 py-3">
        <div className="min-w-0">
          <div className="text-2xs font-semibold tracking-wide text-muted">物理表结构详情</div>
          <div className="mt-0.5 flex flex-wrap items-center gap-2">
            <code className="truncate font-mono text-md font-semibold text-ink">{table.schema}.{table.name}</code>
            {statusMark}
          </div>
        </div>
        <Button
          size="small"
          icon={<ExternalLink className="size-icon-xs" />}
          onClick={() => onOpenFullDetail(table)}
        >
          完整详情
        </Button>
      </div>

      <div className="flex flex-col gap-3 px-4 py-3">
        {table.status === "missing" && (
          <Alert
            type="error"
            showIcon
            title="源表缺失警告"
            description="该表在最近一次同步中当前不可见或不存在，可能已被删除或无权访问。"
          />
        )}
        {table.status === "changed" && (
          <Alert
            type="warning"
            showIcon
            title="结构变化提醒"
            description={`${describeChanges(table.changes)}，建议检查相关数据集与字段绑定。`}
          />
        )}

        <ProDescriptions<SyncedTableRow>
          dataSource={table}
          column={1}
          size="small"
          bordered
          className="of-pro-descriptions"
          columns={[
            {
              title: "物理全名",
              key: "fullName",
              render: (_, r) => <code className="font-mono text-xs">{r.schema}.{r.name}</code>,
            },
            {
              title: "所属连接",
              key: "connection",
              render: () =>
                connection
                  ? `${connection.name} · ${CONNECTION_KIND_LABELS[connection.kind] ?? connection.kind}`
                  : "—",
            },
            {
              title: "表注释",
              key: "comment",
              render: (_, r) => r.comment || "—",
            },
            {
              title: "主键",
              key: "pk",
              render: () =>
                pkColumns.length > 0 ? (
                  <code className="font-mono text-xs font-semibold text-accent">{pkColumns.join("、")}</code>
                ) : (
                  <Text type="secondary" className="text-xs">无</Text>
                ),
            },
            {
              title: "最近同步",
              key: "observedAt",
              render: (_, r) => <span className="tabular-nums">{syncTime(r.observed_at)}</span>,
            },
            {
              title: "引用数据集",
              key: "datasets",
              render: (_, r) =>
                r.datasets.length > 0 ? (
                  <div className="flex flex-col gap-1">
                    {r.datasets.map((dataset) => (
                      <a
                        key={dataset.id}
                        href={elementHref(workspaceId, {
                          kind: "dataset",
                          id: dataset.id,
                          sessionId: null,
                          versionId: versionId ?? undefined,
                        })}
                        className="text-xs text-accent hover:underline"
                      >
                        ↳ {dataset.display_name || dataset.name}
                      </a>
                    ))}
                  </div>
                ) : (
                  <Text type="secondary" className="text-xs">无</Text>
                ),
            },
          ]}
        />

        <div>
          <div className="mb-1.5 flex items-center justify-between">
            <Text strong className="text-xs">列结构</Text>
            <code className="font-mono text-2xs text-muted">{table.columns.length} 列</code>
          </div>
          {table.columns.length > 0 ? (
            <div className="overflow-hidden rounded-sm border border-rule-soft">
              <div className="flex items-center justify-between border-b border-rule-soft bg-rail px-2.5 py-1.5 text-2xs font-medium text-muted">
                <span>列名 / 注释</span>
                <span>类型</span>
              </div>
              <div role="list" className="divide-y divide-rule-soft bg-surface">
                {table.columns.map((column) => {
                  const changeKind = changeByColumn.get(column.name);
                  return (
                    <div key={column.name} role="listitem" className="flex items-center justify-between gap-2 px-2.5 py-1.5 text-xs">
                      <div className="flex min-w-0 items-center gap-1.5">
                        <code className="truncate font-mono text-xs font-semibold text-ink">{column.name}</code>
                        {column.primary_key && (
                          <span className="inline-flex flex-none items-center rounded-xs border border-accent-border bg-accent-soft px-1 font-mono text-2xs leading-tight font-semibold text-accent">
                            PK
                          </span>
                        )}
                        {changeKind && (
                          <span className="inline-flex flex-none items-center rounded-xs border border-warning-border bg-warning-soft px-1 text-2xs leading-tight font-medium text-warning">
                            {CHANGE_LABEL[changeKind]}
                          </span>
                        )}
                        {column.comment && (
                          <span className="truncate text-2xs text-muted">{column.comment}</span>
                        )}
                      </div>
                      <code className="flex-none font-mono text-2xs text-muted">{column.type}</code>
                    </div>
                  );
                })}
              </div>
            </div>
          ) : (
            <div className="rounded-sm border border-rule-soft bg-rail px-3 py-2 text-xs text-muted">
              暂无列信息
            </div>
          )}
        </div>
      </div>
    </Panel>
  );
}
