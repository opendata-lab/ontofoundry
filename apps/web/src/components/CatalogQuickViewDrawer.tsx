import { ProDescriptions } from "@ant-design/pro-components";
import { Button, Drawer, Spin, Tag, Typography } from "antd";
import { ArrowRight, Pencil, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { api } from "../api/client";
import type { Draft, ResourceKind } from "../api/types";
import { byId, identifier, VALUE_KINDS } from "../lib/coreModel";
import { objectMapping } from "../lib/objectMapping";
import { StatusMark } from "./layout";

const { Paragraph, Text } = Typography;

export type CatalogQuickViewItem = {
  id: string;
  kind: ResourceKind;
  name: string;
  displayName: string;
  description: string;
  tags: string[];
  parentName?: string | null;
  propertyCount?: number;
  linkCount?: number;
  documentInstanceCount?: number | null;
  mappingState?: "mapped" | "partial" | "unmapped";
  mappingLabel?: string;
  reading?: string;
  multiplicity?: string;
  metricKind?: string;
  datasetName?: string | null;
  sourceKind?: "table" | "query";
  columnCount?: number | null;
  targetName?: string | null;
  parameterCount?: number;
  effectCount?: number;
};

const QUICK_VIEW_TITLES: Record<ResourceKind, string> = {
  object_type: "实体类型详情快览",
  link_type: "关系详情快览",
  metric: "指标详情快览",
  dataset: "数据集详情快览",
  action: "动作详情快览",
};

/** Right quick-view Drawer for catalog rows, reusing published projections or session drafts. */
export function CatalogQuickViewDrawer({
  open,
  item,
  workspaceId,
  versionId,
  draft,
  canEdit,
  detailHref,
  editHref,
  onClose,
  onNavigate,
}: {
  open: boolean;
  item: CatalogQuickViewItem | null;
  workspaceId: string;
  versionId?: string | null;
  draft?: Draft | null;
  canEdit: boolean;
  detailHref: string;
  editHref: string;
  onClose: () => void;
  onNavigate: (href: string) => void;
}) {
  const [fetched, setFetched] = useState<{ key: string; model: Draft } | null>(null);
  const [loading, setLoading] = useState(false);

  const fetchKey = open && item && !draft && versionId && item.kind === "object_type"
    ? `${workspaceId}:${versionId}:${item.kind}:${item.id}`
    : "";

  useEffect(() => {
    if (!fetchKey || !item || !versionId) {
      setLoading(false);
      return;
    }
    let live = true;
    setLoading(true);
    api.elementPresentation(workspaceId, item.kind, item.id, versionId)
      .then((projection) => {
        if (!live) return;
        setFetched({
          key: fetchKey,
          model: { ...projection.model, material_objects: [], material_links: [] },
        });
      })
      .catch(() => {
        if (live) setFetched(null);
      })
      .finally(() => {
        if (live) setLoading(false);
      });
    return () => { live = false; };
  }, [fetchKey, workspaceId, versionId, item]);

  const activeDraft = draft ?? (fetched?.key === fetchKey ? fetched.model : null);

  const entityDetails = useMemo(() => {
    if (!item || item.kind !== "object_type" || !activeDraft) return null;
    const objectType = byId(activeDraft.object_types, item.id);
    if (!objectType) return null;
    const mapping = objectMapping(activeDraft, objectType);
    const mainDataset = mapping.main?.dataset;
    const dataSource = mainDataset
      ? (mainDataset.schema_name && mainDataset.table_name
          ? `${mainDataset.schema_name}.${mainDataset.table_name}`
          : mainDataset.table_name || mainDataset.display_name || mainDataset.name)
      : mapping.mode === "virtual"
        ? "虚拟父对象（来自子对象）"
        : "未绑定数据集";
    const keyColumns = mapping.main?.key_columns?.length
      ? mapping.main.key_columns.join("、")
      : identifier(activeDraft, objectType.id).map((p) => p.name).join("、") || "—";
    const hops = mapping.relations.map((rel) => {
      const sourceObj = byId(activeDraft.object_types, rel.definition.source_type_id);
      const targetObj = byId(activeDraft.object_types, rel.definition.target_type_id);
      const neighbor = rel.direction === "forward" ? targetObj : sourceObj;
      return {
        id: `${rel.definition.id}:${rel.direction}`,
        direction: rel.direction,
        linkLabel: rel.definition.display_name || rel.definition.name,
        neighborName: neighbor?.display_name || neighbor?.name || "未指定",
        neighborCode: neighbor?.name || "",
      };
    });
    return { mapping, dataSource, keyColumns, hops };
  }, [item, activeDraft]);

  return (
    <Drawer
      open={open && Boolean(item)}
      onClose={onClose}
      mask={false}
      autoFocus={false}
      closable={false}
      destroyOnHidden
      getContainer={false}
      size={410}
      rootClassName="of-quick-drawer"
      title={
        item ? (
          <div className="min-w-0">
            <div className="text-2xs font-semibold tracking-wide text-muted">
              {QUICK_VIEW_TITLES[item.kind]}
            </div>
            <div className="mt-0.5 flex flex-wrap items-center gap-2">
              <span className="text-md font-semibold text-ink">{item.displayName}</span>
              {item.kind === "object_type" && item.mappingState && (
                <StatusMark state={item.mappingState} label={item.mappingLabel} />
              )}
              <code className="font-mono text-2xs font-normal text-muted">{item.name}</code>
            </div>
          </div>
        ) : null
      }
      extra={
        <Button
          type="text"
          size="small"
          icon={<X className="size-icon-sm" />}
          onClick={onClose}
          aria-label="关闭快览"
        />
      }
      footer={
        item ? (
          <div className="flex items-center justify-between gap-2">
            {canEdit && item.kind !== "action" ? (
              <Button
                icon={<Pencil className="size-icon-sm" />}
                onClick={() => onNavigate(editHref)}
              >
                就地编辑
              </Button>
            ) : <span />}
            <Button
              type="primary"
              icon={<ArrowRight className="size-icon-sm" />}
              iconPlacement="end"
              onClick={() => onNavigate(detailHref)}
            >
              打开完整详情
            </Button>
          </div>
        ) : null
      }
    >
      {item && (
        <>
          <div>
            <Text strong className="mb-1 block text-xs">业务说明</Text>
            <Paragraph className="mb-0 text-xs leading-base text-ink-secondary">
              {item.description || "暂无业务说明"}
            </Paragraph>
          </div>

          {item.kind === "object_type" && (
            <>
              <ProDescriptions<CatalogQuickViewItem>
                title="数据映射"
                dataSource={item}
                column={1}
                size="small"
                bordered
                className="of-pro-descriptions"
                columns={[
                  {
                    title: "数据来源",
                    key: "dataSource",
                    render: () => (
                      <code className="font-mono text-xs">
                        {entityDetails?.dataSource ?? (loading ? "读取中…" : item.mappingLabel ?? "—")}
                      </code>
                    ),
                  },
                  {
                    title: "主键字段",
                    key: "keyColumns",
                    render: () => (
                      <code className="font-mono text-xs font-semibold text-accent">
                        {entityDetails?.keyColumns ?? (loading ? "读取中…" : "—")}
                      </code>
                    ),
                  },
                  {
                    title: "继承关系",
                    key: "parentName",
                    render: () => item.parentName || "独立根对象",
                  },
                  {
                    title: "文档实例",
                    key: "documentInstanceCount",
                    render: () => <span className="tabular-nums">{item.documentInstanceCount ?? 0} 条</span>,
                  },
                ]}
              />

              <div>
                <div className="mb-1 flex items-center justify-between">
                  <Text strong className="text-xs">核心属性</Text>
                  <Text type="secondary" className="text-2xs">绿=已绑定 · 橙=待绑定</Text>
                </div>
                {loading ? (
                  <div className="flex items-center justify-center rounded-sm border border-rule-soft bg-rail py-4">
                    <Spin size="small" />
                  </div>
                ) : entityDetails && entityDetails.mapping.properties.length > 0 ? (
                  <div role="list" className="divide-y divide-rule-soft rounded-sm border border-rule-soft bg-surface">
                    {entityDetails.mapping.properties.map(({ property, binding }) => (
                      <div key={property.id} role="listitem" className="flex items-center justify-between gap-2 px-2.5 py-1.5 text-xs">
                        <span className="flex min-w-0 items-center gap-1.5">
                          <span
                            aria-label={binding ? "已绑定" : "待绑定"}
                            className={`size-1.5 flex-none rounded-full ${binding ? "bg-success" : "bg-warning"}`}
                          />
                          <span className="truncate font-medium text-ink">
                            {property.display_name || property.name}
                          </span>
                          <code className="truncate font-mono text-2xs text-muted">{property.name}</code>
                        </span>
                        <code className="flex-none font-mono text-2xs text-muted">
                          {VALUE_KINDS[property.value_kind] ?? property.value_kind}
                        </code>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="rounded-sm border border-rule-soft bg-rail px-3 py-2 text-xs text-muted">
                    共 {item.propertyCount ?? 0} 个属性
                  </div>
                )}
              </div>

              <div>
                <Text strong className="mb-1 block text-xs">直接关系（1 跳）</Text>
                <div className="rounded-sm border border-rule-soft bg-rail p-2.5">
                  {loading ? (
                    <div className="flex items-center justify-center py-2">
                      <Spin size="small" />
                    </div>
                  ) : entityDetails && entityDetails.hops.length > 0 ? (
                    <div className="flex flex-col gap-1.5">
                      {entityDetails.hops.map((hop) => (
                        <div key={hop.id} className="flex items-center justify-between gap-2 rounded-xs border border-rule-soft bg-surface px-2.5 py-1.5 text-xs">
                          <span className="min-w-0 truncate">
                            {hop.direction === "forward" ? (
                              <>
                                <span className="font-medium text-accent">{item.displayName}</span>
                                <span className="mx-1.5 text-muted">→ {hop.linkLabel} →</span>
                                <span className="font-medium text-ink">{hop.neighborName}</span>
                              </>
                            ) : (
                              <>
                                <span className="font-medium text-ink">{hop.neighborName}</span>
                                <span className="mx-1.5 text-muted">→ {hop.linkLabel} →</span>
                                <span className="font-medium text-accent">{item.displayName}</span>
                              </>
                            )}
                          </span>
                          {hop.neighborCode && (
                            <code className="flex-none font-mono text-2xs text-muted">{hop.neighborCode}</code>
                          )}
                        </div>
                      ))}
                    </div>
                  ) : (
                    <Text type="secondary" className="text-xs">
                      {item.linkCount ? `共 ${item.linkCount} 条关联关系` : "暂无直接关系"}
                    </Text>
                  )}
                </div>
              </div>
            </>
          )}

          {item.kind === "link_type" && (
            <ProDescriptions<CatalogQuickViewItem>
              title="关系信息"
              dataSource={item}
              column={1}
              size="small"
              bordered
              className="of-pro-descriptions"
              columns={[
                { title: "关系含义", key: "reading", render: () => item.reading || "—" },
                { title: "基数", key: "multiplicity", render: () => item.multiplicity || "—" },
              ]}
            />
          )}

          {item.kind === "metric" && (
            <ProDescriptions<CatalogQuickViewItem>
              title="指标信息"
              dataSource={item}
              column={1}
              size="small"
              bordered
              className="of-pro-descriptions"
              columns={[
                { title: "类型", key: "metricKind", render: () => item.metricKind || "—" },
                { title: "数据集", key: "datasetName", render: () => item.datasetName || "未指定" },
              ]}
            />
          )}

          {item.kind === "dataset" && (
            <ProDescriptions<CatalogQuickViewItem>
              title="数据集信息"
              dataSource={item}
              column={1}
              size="small"
              bordered
              className="of-pro-descriptions"
              columns={[
                { title: "来源", key: "sourceKind", render: () => (item.sourceKind === "query" ? "表达式" : "数据表") },
                { title: "列数", key: "columnCount", render: () => item.columnCount ?? "未探测" },
              ]}
            />
          )}

          {item.kind === "action" && (
            <ProDescriptions<CatalogQuickViewItem>
              title="动作信息"
              dataSource={item}
              column={1}
              size="small"
              bordered
              className="of-pro-descriptions"
              columns={[
                { title: "作用对象", key: "targetName", render: () => item.targetName || "全局动作" },
                { title: "参数", key: "parameterCount", render: () => item.parameterCount ?? 0 },
                { title: "效果", key: "effectCount", render: () => item.effectCount ?? 0 },
              ]}
            />
          )}

          {item.tags.length > 0 && (
            <div>
              <Text strong className="mb-1 block text-xs">标签</Text>
              <div className="flex flex-wrap gap-1">
                {item.tags.map((label) => (
                  <Tag key={label} className="m-0">{label}</Tag>
                ))}
              </div>
            </div>
          )}
        </>
      )}
    </Drawer>
  );
}
