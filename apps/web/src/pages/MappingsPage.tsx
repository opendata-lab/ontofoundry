import { Button } from "antd";
import { RefreshCw } from "lucide-react";
import { useCallback, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { DocumentMaterials } from "../components/DocumentMaterials";
import { TableSyncDialog } from "../components/TableSyncDialog";
import { TableSyncPanel, type SyncedTableSummary } from "../components/TableSyncPanel";
import { PageBody, PageTabs } from "../components/layout";
import { useWorkspaceContext } from "../hooks/useWorkspaceContext";
import { useWorkspacePermissions } from "../hooks/useWorkspacePermissions";

export function MappingsPage() {
  const { workspace } = useWorkspaceContext();
  const { canEdit, canManage } = useWorkspacePermissions();
  const [params] = useSearchParams();
  const [tab, setTab] = useState("tables");
  const [syncing, setSyncing] = useState(false);
  const [connection, setConnection] = useState(params.get("connection") ?? "");
  const [refreshKey, setRefreshKey] = useState(0);
  const [summary, setSummary] = useState<SyncedTableSummary>({ total: 0, changed: 0, missing: 0 });
  const handleSummary = useCallback((next: SyncedTableSummary) => setSummary(next), []);

  const headerNote = tab === "tables" && (summary.changed > 0 || summary.missing > 0) ? (
    <span className="inline-flex items-center gap-2">
      {summary.changed > 0 && (
        <span className="inline-flex items-center rounded-xs border border-warning-border bg-warning-soft px-2 py-0.5 text-xs font-medium text-warning">
          {summary.changed} 处结构变化
        </span>
      )}
      {summary.missing > 0 && (
        <span className="inline-flex items-center rounded-xs border border-danger-border bg-danger-soft px-2 py-0.5 text-xs font-medium text-danger">
          {summary.missing} 张表已消失
        </span>
      )}
    </span>
  ) : undefined;

  return (
    <div className="flex h-full min-h-0 flex-col bg-canvas">
      <PageTabs
        title="数据管理"
        note={headerNote}
        actions={
          canEdit && tab === "tables" ? (
            <Button type="primary" icon={<RefreshCw size={14} />} onClick={() => setSyncing(true)}>
              同步数据表
            </Button>
          ) : undefined
        }
        activeKey={tab}
        onChange={setTab}
        items={[
          {
            key: "tables",
            label: "数据表",
            children: (
              <PageBody>
                <TableSyncPanel
                  workspaceId={workspace.id}
                  versionId={workspace.version_id}
                  refreshKey={refreshKey}
                  onConnectionChange={setConnection}
                  onSummaryChange={handleSummary}
                  initialConnection={params.get("connection") ?? undefined}
                  initialSchema={params.get("schema") ?? ""}
                  canManage={canEdit}
                />
              </PageBody>
            ),
          },
          {
            key: "documents",
            label: "文档",
            children: (
              <PageBody>
                <DocumentMaterials workspace={workspace} canEdit={canEdit} canManage={canManage} />
              </PageBody>
            ),
          },
        ]}
      />
      {canEdit && syncing && (
        <TableSyncDialog
          workspaceId={workspace.id}
          initialConnection={connection}
          initialSchema={params.get("schema") ?? ""}
          initialTable={params.get("table") ?? undefined}
          onClose={() => {
            setSyncing(false);
            setRefreshKey((v) => v + 1);
          }}
        />
      )}
    </div>
  );
}
