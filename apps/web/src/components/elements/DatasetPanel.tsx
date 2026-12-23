import { ProForm, ProTable } from "@ant-design/pro-components";
import { Alert, App, Button, Descriptions, Empty, Input, Radio, Typography } from "antd";
import { useConnectionNames } from "../../hooks/useConnectionNames";
import { Eye, ScanLine } from "lucide-react";
import { useLayoutEffect, useRef, useState } from "react";
import { datasetApi } from "../../api/client";
import type { Dataset, DatasetCheckResult, DatasetPreview, Draft } from "../../api/types";
import { byId, upsert, metricsOnDataset } from "../../lib/coreModel";
import { diffDatasetFields } from "../../lib/elementDiff";
import type { ElementRequest, ElementTab } from "../../lib/elementInspector";
import { ContentBlock, FormRow, SectionTitle, SourceFieldsLayout } from "../layout";
import { DirtyFieldLabel } from "./ElementFormParts";
import { ElementLink } from "./ElementPanels";
import { DatasetLocationFields } from "./DatasetLocationFields";
import { DatasetSnapshotFields } from "../DatasetSnapshotFields";

const { Text, Paragraph } = Typography;

export function DatasetPanel({ draft, baseDraft, dataset, editing, change, open, tab = "basic", canPreview = false, revision, active = true }: {
  draft: Draft; baseDraft?: Draft | null; dataset: Dataset; editing: boolean; change: (next: Draft) => void; open: (request: ElementRequest) => void;
  tab?: ElementTab; canPreview?: boolean; revision?: number | null; active?: boolean;
}) {
  const { modal } = App.useApp();
  const [checked, setChecked] = useState<{ signature: string; result: DatasetCheckResult } | null>(null);
  const [preview, setPreview] = useState<{ signature: string; result: DatasetPreview } | null>(null);
  const [busy, setBusy] = useState<"validate" | "preview" | null>(null);
  const [error, setError] = useState("");
  const generation = useRef(0);
  const signature = JSON.stringify(dataset);
  useLayoutEffect(() => {
    setBusy(null);
    return () => { generation.current += 1; };
  }, [active, draft.workspace_id, signature, revision, tab]);
  const result = checked?.signature === signature ? checked.result : null;
  const rows = preview?.signature === signature ? preview.result : null;
  const connectionNames = useConnectionNames(draft.workspace_id, active);
  const update = (patch: Partial<Dataset>) => {
    generation.current += 1;
    setBusy(null);
    setError("");
    change(upsert(draft, "datasets", { ...dataset, ...patch }));
  };
  const check = async (showPreview = false) => {
    if (!active || tab !== "fields" || (showPreview && !canPreview)) return;
    const attempt = ++generation.current;
    setBusy(showPreview ? "preview" : "validate");
    setError("");
    try {
      if (showPreview) {
        const value = await datasetApi.preview(draft.workspace_id, dataset);
        if (attempt === generation.current) setPreview({ signature, result: value });
      } else {
        const value = await datasetApi.validate(draft.workspace_id, dataset, revision);
        if (attempt !== generation.current) return;
        const next = { ...dataset, columns: value.columns ?? dataset.columns };
        if (value.valid) change(upsert(draft, "datasets", next));
        setChecked({ signature: JSON.stringify(value.valid ? next : dataset), result: value });
      }
    } catch (problem) {
      if (attempt === generation.current) setError(problem instanceof Error ? problem.message : "来源校验失败");
    } finally {
      if (attempt === generation.current) setBusy(null);
    }
  };
  const source = dataset.source_kind === "query";
  const dirtyFields = editing
    ? diffDatasetFields(byId(baseDraft?.datasets ?? [], dataset.id), dataset)
    : new Set<string>();
  const objects = draft.object_types.filter((object) => draft.mappings.some((mapping) => mapping.type_id === object.id && mapping.sources.some((item) => item.dataset_id === dataset.id)));
  const links = draft.link_types.filter((link) =>
    (link.data_join?.kind === "mapping_table" && link.data_join.dataset_id === dataset.id) ||
    draft.mappings.some((mapping) => {
      const binding = mapping.inherited_link_bindings[link.id];
      return binding?.kind === "mapping_table" && binding.dataset_id === dataset.id;
    }));

  if (tab === "fields") return <SourceFieldsLayout source={<div className="flex min-w-0 flex-col gap-4">
    {error && <Alert type="error" showIcon title={error} />}
    <ContentBlock className="source-fields-source" data-dataset-section="source">
      <SectionTitle title="来源定义" note={editing ? "橙点标记为已改动" : undefined}>
        <Button size="small" icon={<ScanLine size={14} />} loading={busy === "validate"} disabled={!active || !!busy || !dataset.connection_id} onClick={() => void check()}>校验并探测列</Button>
      </SectionTitle>
      {editing ? <ProForm submitter={false} autoFocusFirstInput={false} layout="vertical" component="div" size="small">
        <ProForm.Item label={<DirtyFieldLabel label="来源方式" dirty={dirtyFields.has("source_kind")} />}>
          <Radio.Group value={dataset.source_kind ?? "table"} options={[{ label: "基于表", value: "table" }, { label: "基于表达式", value: "query" }]} onChange={(event) => modal.confirm({ title: "切换来源方式", content: "切换后需重新选择表或填写 SQL，并重新探测列。", okText: "切换", cancelText: "取消", onOk: () => update({ source_kind: event.target.value, schema_name: null, table_name: event.target.value === "table" ? "" : null, query_sql: event.target.value === "query" ? "" : null, columns: null, snapshot_date_column: null }) })} />
        </ProForm.Item>
        <DatasetLocationFields active={active} workspaceId={draft.workspace_id} dataset={dataset} nameField={null} onChange={update} />
        {source && (
          <ProForm.Item
            label={<DirtyFieldLabel label="只读 SELECT" dirty={dirtyFields.has("query_sql")} />}
            className={`mb-0 ${dirtyFields.has("query_sql") ? "of-dirty-field" : ""}`.trim()}
            extra="支持非递归 CTE、JOIN、UNION；只能使用同一连接的已登记表。"
          >
            <Input.TextArea aria-label="数据集 SQL" className="font-mono" value={dataset.query_sql ?? ""} autoSize={{ minRows: 4, maxRows: 20 }} onChange={(event) => update({ query_sql: event.target.value, columns: null })} />
          </ProForm.Item>
        )}
      </ProForm> : <>
        <Descriptions size="small" column={1} items={[
          { key: "kind", label: "来源方式", children: source ? "基于表达式" : "基于表" },
          { key: "table", label: "表位置", children: source ? "只读 SELECT" : <code className="font-mono text-xs">{[dataset.schema_name, dataset.table_name].filter(Boolean).join(".") || "未指定"}</code> },
        ]} />
        {source && <Paragraph className="mb-0 whitespace-pre-wrap break-words font-mono">{dataset.query_sql}</Paragraph>}
      </>}
    </ContentBlock>
    {result && <ContentBlock>
      <SectionTitle title="校验结果" />
      <Alert type={result.valid ? "success" : "error"} showIcon title={result.valid ? "来源校验通过" : "来源尚未就绪"} />
      {result.diagnostics.length > 0 && <ProTable size="small" className="of-pro-table" cardProps={false} search={false} options={false} toolBarRender={false} rowKey={(diagnostic) => diagnostic.code + diagnostic.path} pagination={false} dataSource={result.diagnostics} columns={[{ title: "位置", dataIndex: "path" }, { title: "说明", dataIndex: "message" }]} />}
    </ContentBlock>}
    </div>} fields={<ContentBlock data-dataset-section="columns">
      <SectionTitle title="字段结构" note={`${dataset.columns?.length ?? 0} 个`} />
      <ProTable
        size="small"
        className="of-pro-table"
        cardProps={false}
        search={false}
        options={false}
        toolBarRender={false}
        rowKey="name"
        pagination={false}
        dataSource={dataset.columns ?? []}
        locale={{ emptyText: <Empty description="请先校验并探测列" /> }}
        columns={[
          { title: "列名", dataIndex: "name", render: (_, column) => <code className="font-mono text-xs">{column.name}</code> },
          { title: "物理类型", dataIndex: "physical_type", render: (_, column) => <code className="font-mono text-xs text-muted">{column.physical_type || "—"}</code> },
          { title: "注释", dataIndex: "comment", render: (_, column) => column.comment || <Text type="secondary">—</Text> },
          { title: "用途", key: "usage", render: (_, column) => [column.name === dataset.snapshot_date_column ? "快照日期" : "", ...draft.metrics.filter((metric) => metric.kind !== "ratio" && metric.dataset_id === dataset.id && metric.time_field?.column === column.name).map(() => "指标时间")].filter(Boolean).join("、") || "—" },
        ]}
      />
    </ContentBlock>}>
    {canPreview && <ContentBlock data-dataset-section="preview">
      <SectionTitle title="数据预览">
        <Button size="small" icon={<Eye size={14} />} loading={busy === "preview"} disabled={!active || !!busy || !dataset.connection_id} onClick={() => void check(true)}>预览前 20 行</Button>
      </SectionTitle>
      <Text type="secondary" className="text-xs">按当前权限执行只读查询，不统计全表行数。</Text>
      {rows ? <ProTable size="small" className="of-pro-table" cardProps={false} search={false} options={false} toolBarRender={false} rowKey="__key" pagination={false} dataSource={rows.items.map((item, idx) => ({ __key: String(idx), item }))} columns={rows.columns.map((column) => ({ title: column.name, key: column.name, render: (_: unknown, record: { __key: string; item: Record<string, unknown> }) => record.item[column.name] == null ? "—" : String(record.item[column.name]) }))} scroll={{ x: true }} /> : <Empty description="点击预览查看样例数据" />}
    </ContentBlock>}
  </SourceFieldsLayout>;

  return <div className="flex flex-col gap-4">
    <ContentBlock>
      <SectionTitle title="基本信息" note={editing ? "橙点标记为已改动" : undefined} />
      {editing ? (
        <ProForm submitter={false} autoFocusFirstInput={false} component="div" layout="vertical" size="small" className="of-element-pro-form">
          <FormRow>
            <ProForm.Item
              label={<DirtyFieldLabel label="名称" dirty={dirtyFields.has("display_name")} />}
              className={dirtyFields.has("display_name") ? "of-dirty-field" : undefined}
            >
              <Input aria-label="数据集名称" value={dataset.display_name ?? ""} onChange={(event) => update({ display_name: event.target.value })} />
            </ProForm.Item>
            <ProForm.Item
              label={<DirtyFieldLabel label="英文标识" dirty={dirtyFields.has("name")} />}
              className={dirtyFields.has("name") ? "of-dirty-field" : undefined}
            >
              <Input aria-label="数据集英文标识" className="font-mono" value={dataset.name} onChange={(event) => update({ name: event.target.value })} />
            </ProForm.Item>
          </FormRow>
          <Descriptions size="small" column={3} className="mb-3" items={[
            { key: "source", label: "来源方式", children: source ? "基于表达式" : "基于表" },
            { key: "connection", label: "连接", children: dataset.connection_id ? connectionNames.get(dataset.connection_id) ?? "已绑定连接" : "未绑定连接" },
            { key: "dialect", label: "引擎", children: dataset.dialect ?? "未指定" },
          ]} />
          <ProForm.Item
            label={<DirtyFieldLabel label="快照日期列" dirty={dirtyFields.has("snapshot_date_column")} />}
            className={dirtyFields.has("snapshot_date_column") ? "of-dirty-field" : undefined}
          >
            <DatasetSnapshotFields dataset={dataset} onChange={update} />
          </ProForm.Item>
          <ProForm.Item
            label={<DirtyFieldLabel label="描述" dirty={dirtyFields.has("description")} />}
            className={`mb-0 ${dirtyFields.has("description") ? "of-dirty-field" : ""}`.trim()}
          >
            <Input.TextArea aria-label="数据集描述" value={dataset.description} autoSize={{ minRows: 2, maxRows: 6 }} onChange={(event) => update({ description: event.target.value })} />
          </ProForm.Item>
        </ProForm>
      ) : (
        <Descriptions column={2} size="small" items={[
          { key: "name", label: "名称", children: dataset.display_name || dataset.name },
          { key: "id", label: "英文标识", children: <code className="font-mono text-xs">{dataset.name}</code> },
          { key: "source", label: "来源方式", children: source ? "基于表达式" : "基于表" },
          { key: "connection", label: "连接", children: dataset.connection_id ? connectionNames.get(dataset.connection_id) ?? "已绑定连接" : "未绑定连接" },
          { key: "dialect", label: "引擎", children: dataset.dialect ?? "未指定" },
          { key: "snapshot", label: "快照日期列", children: dataset.snapshot_date_column ?? "不是快照" },
          { key: "description", label: "描述", span: 2, children: dataset.description || "暂无描述" },
        ]} />
      )}
    </ContentBlock>
    <div className="flex flex-col gap-4" data-dataset-section="references">
      {([{ label: "对象映射", kind: "object_type", items: objects }, { label: "关系映射", kind: "link_type", items: links }, { label: "指标", kind: "metric", items: metricsOnDataset(draft, dataset.id) }] as const).map((group) => <ContentBlock key={group.kind}>
        <SectionTitle title={group.label} note={`${group.items.length} 个引用`} />
        {group.items.length ? <ProTable size="small" className="of-pro-table" cardProps={false} search={false} options={false} toolBarRender={false} rowKey="id" pagination={false} dataSource={[...group.items]} columns={[{ title: "名称", key: "name", render: (_, item) => <ElementLink onClick={() => open({ kind: group.kind, id: item.id })}>{item.display_name || item.name}</ElementLink> }]} /> : <Text type="secondary">暂无引用</Text>}
      </ContentBlock>)}
    </div>
  </div>;
}
