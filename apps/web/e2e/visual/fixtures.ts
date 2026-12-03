import type { Page } from "@playwright/test";
import { readFileSync } from "node:fs";
import { effectiveProperties, effectiveLinks, isA } from "../../src/lib/coreModel";
import { objectMapping } from "../../src/lib/objectMapping";
import { documentDisplayText } from "../../src/lib/instanceDisplay";
import type { CoreDraft } from "../../src/api/core.generated";
import type {
  DataConnection,
  Comparison,
  Draft,
  EvidenceView,
  MergeConflict,
  Member,
  Metric,
  ModelingSession,
  PublishIssues,
  PublishPreview,
  UnpublishedChange,
  VersionSummary,
  Workspace,
} from "../../src/api/types";

export const WORKSPACE_ID = "ws-visual-demo";

type ExampleInstances = { material_objects?: Partial<Draft["material_objects"][number]>[]; material_links?: Partial<Draft["material_links"][number]>[] };

// Instances left core-1 for the instance store; the backend fixture keeps the examples' instances.
const INSTANCE_FIXTURES = JSON.parse(
  readFileSync(new URL("../../../api/tests/fixtures/document_instances.json", import.meta.url), "utf8"),
) as Record<string, ExampleInstances>;

function readExample(fileName: string): CoreDraft & ExampleInstances {
  const fileUrl = new URL(`../../../../docs/design/core-1-examples/${fileName}`, import.meta.url);
  const parsed = JSON.parse(readFileSync(fileUrl, "utf8")) as { draft: CoreDraft };
  return structuredClone({ ...parsed.draft, ...(INSTANCE_FIXTURES[fileName.replace(/\.json$/, "")] ?? {}) });
}

/** Serves the instance store reads the client merges into drafts; other requests pass through. */
async function mockInstances(page: Page, draft: Draft) {
  const items = [
    ...draft.material_objects.map((element) => ({ target_kind: "material_object", element })),
    ...draft.material_links.map((element) => ({ target_kind: "material_link", element })),
  ].map((item) => ({ ...item, target_id: item.element.id, revision: 1, state: "active", session_id: null, hash: "0".repeat(64) }));
  await page.route(
    (url) => url.pathname.startsWith("/api/") && /\/(instances|instance-baseline)$/.test(url.pathname),
    (route) => route.fulfill({ json: { change_sequence: 1, items } }),
  );
}

function toStoredDraft(source: CoreDraft & ExampleInstances): Draft {
  return {
    schema_version: "core-1",
    workspace_id: source.workspace_id,
    object_types: (source.object_types ?? []).map((o) => ({
      description: "",
      synonyms: [],
      tags: [],
      evidence: [],
      extends: null,
      derived_by: [],
      title_property_id: null,
      ...o,
    })),
    properties: (source.properties ?? []).map((p) => ({
      description: "",
      synonyms: [],
      evidence: [],
      identifier: false,
      unique: false,
      required: false,
      value_type_id: null,
      ...p,
    })),
    link_types: (source.link_types ?? []).map((l) => ({
      description: "",
      synonyms: [],
      tags: [],
      evidence: [],
      verbalizes: [],
      source_role_name: null,
      target_role_name: null,
      data_join: null,
      ...l,
    })),
    rules: (source.rules ?? []).map((r) => ({ description: "", evidence: [], ...r })),
    metrics: (source.metrics ?? []).map((m) => {
      const common = { description: "", synonyms: [], evidence: [] };
      if (m.kind === "simple") return { ...common, filters: [], measure: null, time_field: null, ...m } as Metric;
      if (m.kind === "expression") return { ...common, value_kind: null, time_field: null, ...m } as Metric;
      return { ...common, ...m } as Metric;
    }),
    datasets: (source.datasets ?? []).map((d) => ({
      source_kind: "table" as const,
      connection_id: null,
      display_name: null,
      query_sql: null,
      table_name: null,
      description: "",
      dialect: null,
      schema_name: null,
      snapshot_date_column: null,
      columns: null,
      ...d,
    })),
    mappings: (source.mappings ?? []).map((m) => ({
      fields: {},
      membership_source_id: null,
      inherited_link_bindings: {},
      ...m,
      sources: (m.sources ?? []).map((s) => ({ key_columns: [], ...s })),
    })),
    material_objects: (source.material_objects ?? []).map((o) => ({ values: {}, evidence: [], ...o }) as Draft["material_objects"][number]),
    material_links: (source.material_links ?? []).map((l) => ({ evidence: [], ...l }) as Draft["material_links"][number]),
    value_types: (source.value_types ?? []).map((v) => ({ description: "", evidence: [], display_name: null, ...v })),
    actions: (source.actions ?? []).map((a) => ({
      description: "",
      display_name: null,
      synonyms: [],
      tags: [],
      target_type_id: null,
      evidence: [],
      ...a,
      parameters: (a.parameters ?? []).map((p) => ({
        display_name: null,
        value_type_id: null,
        required: true,
        description: "",
        ...p,
      })),
      effects: (a.effects ?? []).map((e) => ({ description: "", ...e })),
    })),
  };
}

/**
 * Deterministic core-1 draft built from the inheritance and partial-mapping
 * examples so both tabs of MappingsPage render every visual state (registered
 * datasets, snapshot tags, metric/object counts, independent/shared/virtual/unbound
 * modes, and mapped/partial/unmapped StatusMark states).
 */
function buildMappingsDraft(): Draft {
  const inheritance = readExample("06-inheritance.json");
  const partial = readExample("10-partial.json");

  inheritance.workspace_id = WORKSPACE_ID;

  // Give one dataset a daily snapshot column so the snapshot Tag renders.
  const contracts = inheritance.datasets?.find((d) => d.name === "contracts");
  if (contracts) {
    contracts.snapshot_date_column = "stat_date";
  }

  // Leave one property unbound on `supplier` so the partial state (1/2) renders.
  const supplierMapping = inheritance.mappings?.find((m) => m.id === "f3a4f071-6959-5546-8efd-2d24bb6123bc");
  if (supplierMapping?.fields) {
    delete supplierMapping.fields.name;
  }

  // Append the unmapped `city` object and its identifier property from 10-partial.
  const cityObject = partial.object_types?.find((o) => o.name === "city");
  const cityProps = (partial.properties ?? []).filter((p) => p.owner_type_id === cityObject?.id);
  if (cityObject) {
    inheritance.object_types = [...(inheritance.object_types ?? []), cityObject];
    inheritance.properties = [...(inheritance.properties ?? []), ...cityProps];
  }

  return toStoredDraft(inheritance);
}

const FIXTURE_DRAFT = buildMappingsDraft();

const FIXTURE_WORKSPACE: Workspace = {
  id: WORKSPACE_ID,
  name: "星河零售示例空间",
  slug: "xinghe-retail-demo",
  description: "用于界面视觉回归测试的虚构工作空间",
  current_version: 3,
  version_id: "ver-visual-demo-3",
  version_sha256: "a".repeat(64),
  updated_at: "2026-10-16T08:00:00Z",
  is_public: false,
  role: "admin",
  visibility: "member",
  object_type_count: FIXTURE_DRAFT.object_types.length,
  link_type_count: FIXTURE_DRAFT.link_types.length,
};

const FIXTURE_WORKSPACES: Workspace[] = [
  FIXTURE_WORKSPACE,
  {
    ...FIXTURE_WORKSPACE,
    id: "ws-visual-lab",
    name: "云杉设备示例空间",
    slug: "yunshan-equipment-demo",
    description: "设备与维护记录的虚构建模空间",
    role: "member",
    current_version: null,
    version_id: null,
    version_sha256: null,
    object_type_count: 0,
    link_type_count: 0,
  },
  {
    ...FIXTURE_WORKSPACE,
    id: "ws-visual-reader",
    name: "青禾供应链示例空间",
    slug: "qinghe-supply-demo",
    description: "供访客查看的虚构本体",
    is_public: true,
    role: null,
    visibility: "public",
    object_type_count: 6,
    link_type_count: 4,
  },
];

const FIXTURE_CONNECTIONS: DataConnection[] = [
  {
    id: "conn-visual-retail",
    name: "星河零售只读库",
    kind: "postgresql",
    host: "retail-db.example.invalid",
    port: 5432,
    database: "xinghe_demo",
    username: "demo_reader",
  },
  {
    id: "conn-visual-equipment",
    name: "云杉设备分析库",
    kind: "mysql",
    host: "equipment-db.example.invalid",
    port: 3306,
    database: "yunshan_demo",
    username: "demo_reader",
  },
];

const FIXTURE_MEMBERS: Member[] = [
  { id: 1, user_id: "user-visual-demo", username: "linxiao", display_name: "林晓", role: "admin", last_login_at: "2026-11-12T08:00:00Z" },
  { id: 2, user_id: "user-visual-member", username: "chenning", display_name: "陈宁", role: "member", last_login_at: "2026-11-12T08:00:00Z" },
];

const FIXTURE_VERSIONS: VersionSummary[] = [3, 2, 1].map((version) => ({
  workspace_id: WORKSPACE_ID,
  version_id: `ver-visual-demo-${version}`,
  version_sha256: String(version).repeat(64),
  version_content_sha256: String(version).repeat(64),
  normalized_snapshot_sha256: String(version).repeat(64),
  version,
  status: "published",
  message: ["", "初始本体", "补充合同与当事人关系", "补充设备与车辆继承关系"][version],
  published_at: `2026-10-${13 + version}T08:00:00Z`,
  validation: {
    standard: "core-1",
    schema_status: "passed",
    semantic_status: "passed",
    errors: [],
    warnings: [],
    publishable: true,
  },
  counts: {
    object_types: FIXTURE_DRAFT.object_types.length,
    link_types: FIXTURE_DRAFT.link_types.length,
    attributes: FIXTURE_DRAFT.properties.length,
    rules: FIXTURE_DRAFT.rules.length,
    metrics: FIXTURE_DRAFT.metrics.length,
  },
}));

export async function mockMappingsApi(page: Page) {
  const base = `/api/v1/workspaces/${WORKSPACE_ID}`;
  const syncJob = { id: "visual-sync", connection_id: "conn-visual-retail", schema_name: "public", scope: "all", state: "succeeded", total: 3, processed: 3, available: 3, failed: 0, duration_ms: 240, error: null, batches: [{ id: "visual-batch", ordinal: 0, state: "succeeded", attempt: 1, duration_ms: 240, error: null, tables: ["parties", "daily_sales", "fiction_stores"], results: [{ table_name: "parties", state: "succeeded" }, { table_name: "daily_sales", state: "succeeded" }, { table_name: "fiction_stores", state: "succeeded" }] }] };
  const responses: Record<string, unknown> = {
    "/api/v1/auth/me": { id: "user-visual-demo", username: "linxiao", display_name: "林晓", email: null, is_platform_admin: false, local_account: true },
    "/api/v1/workspaces": { items: FIXTURE_WORKSPACES },
    [base]: FIXTURE_WORKSPACE,
    [`${base}/versions/${FIXTURE_WORKSPACE.version_id}/presentation`]: { version: FIXTURE_VERSIONS[0], model: FIXTURE_DRAFT },
    [`${base}/connections`]: { items: FIXTURE_CONNECTIONS },
    [`${base}/members`]: { items: FIXTURE_MEMBERS },
    [`${base}/versions`]: { items: FIXTURE_VERSIONS },
    [`${base}/connections/conn-visual-retail/schemas`]: { items: ["public", "fiction_archive"] },
    [`${base}/connections/conn-visual-retail/tables`]: { items: [{ name: "parties" }, { name: "daily_sales" }, { name: "fiction_stores" }] },
    [`${base}/connections/conn-visual-retail/assets/sync-jobs`]: syncJob,
    [`${base}/connections/conn-visual-retail/assets/sync-jobs/visual-sync`]: syncJob,
    [`${base}/connections/conn-visual-retail/assets`]: {
      connection_id: "conn-visual-retail",
      version_id: null,
      metadata_snapshot_id: "snapshot-visual-retail",
      observed_at: "2026-10-17T02:00:00Z",
      error: null,
      changes: [],
      status: "ready",
      items: [
        { name: "parties", schema: "public", observed_at: "2026-10-17T02:00:00Z", comment: "当事人主数据", missing: false, datasets: [], columns: [{ name: "party_id", type: "varchar(32)", primary_key: true, nullable: false }, { name: "party_name", type: "varchar(120)", primary_key: false, nullable: false }, { name: "level", type: "varchar(16)", primary_key: false, nullable: true }] },
        { name: "daily_sales", schema: "public", observed_at: "2026-10-17T02:00:00Z", comment: "门店日销售汇总", missing: false, datasets: [], columns: [{ name: "stat_date", type: "date", primary_key: true, nullable: false }, { name: "store_id", type: "varchar(16)", primary_key: true, nullable: false }, { name: "amount", type: "numeric(12,2)", primary_key: false, nullable: true }] },
        { name: "legacy_refunds", schema: "public", observed_at: "2026-10-17T02:00:00Z", comment: "已下线的退款表", missing: true, datasets: [], columns: [{ name: "refund_id", type: "varchar(32)", primary_key: true, nullable: false }] },
      ],
    },
  };
  // Match the backend prefix only: a "**/api/**" glob also catches Vite's
  // /src/api/*.ts modules and stops the app from loading.
  await page.route(
    (url) => url.pathname.startsWith("/api/"),
    async (route) => {
      const { pathname, searchParams } = new URL(route.request().url());
      if (pathname.endsWith("/assets/synced")) {
        // Only the synced schema is registered; fiction_archive exists on the server but was never synced.
        await route.fulfill({ json: { items: [{ schema: "public", assets: responses[pathname.replace(/\/synced$/, "")] }] } });
      } else if (pathname.endsWith("/assets") && searchParams.get("schema_name") === "fiction_archive") {
        await route.fulfill({ json: { ...(responses[pathname] as object), items: [], observed_at: null } });
      } else {
        await route.fulfill({ json: responses[pathname] ?? { items: [] } });
      }
    },
  );
  await mockFocusedReads(page, FIXTURE_DRAFT);
}

export const REVIEW_SESSION_ID = "session-visual-review";

const SUPPLIER = FIXTURE_DRAFT.object_types.find((item) => item.name === "supplier")!;
const REVIEW_EVIDENCE: EvidenceView[] = [
  {
    kind: "material",
    id: "evidence-visual-supplier",
    material_id: "material-visual-guide",
    material_sha256: "b".repeat(64),
    material_name: "星河采购业务说明.md",
    material_archived: false,
    locator: { line_start: 12, line_end: 14, heading: "供应商范围" },
    quote: "供应商是向星河零售提供商品或服务的组织，统一登记名称与供应范围。",
  },
  {
    kind: "manual",
    id: "evidence-visual-confirmation",
    created_by: "林晓",
    created_at: "2026-10-17T02:00:00Z",
    note: "已确认供应商范围包含商品与服务。",
  },
];

const REVIEW_UNPUBLISHED_CHANGES: UnpublishedChange[] = [
  {
    target_kind: "object_type",
    target_id: SUPPLIER.id,
    action: "updated",
    display_name: "供应商",
    owner_label: null,
    before: { ...SUPPLIER, description: "提供商品的组织", evidence: [] },
    after: { ...SUPPLIER, description: "提供商品或服务的组织", evidence: REVIEW_EVIDENCE },
    field_changes: [{ path: "description", before: "提供商品的组织", after: "提供商品或服务的组织" }],
    undo_event_id: "ev-visual-supplier",
    undoable_event_ids: ["ev-visual-supplier"],
    atomic_group_id: null,
    dependent_event_ids: ["ev-visual-property"],
    actor_id: "user-visual-demo",
    actor_display_name: "林晓",
    actor_kind: "agent",
    at: "2026-10-17T02:00:00Z",
  },
  {
    target_kind: "property",
    target_id: "property-visual-service-scope",
    action: "added",
    display_name: "供应范围",
    owner_label: "供应商",
    before: null,
    after: {
      id: "property-visual-service-scope",
      owner_type_id: SUPPLIER.id,
      display_name: "供应范围",
      name: "service_scope",
      value_kind: "string",
      description: "供应商提供的商品或服务范围",
      identifier: false,
      unique: false,
      required: false,
      synonyms: [],
      evidence: [],
    },
    field_changes: [],
    undo_event_id: "ev-visual-property",
    undoable_event_ids: ["ev-visual-property"],
    atomic_group_id: null,
    dependent_event_ids: [],
    actor_id: "user-visual-demo",
    actor_display_name: "林晓",
    actor_kind: "agent",
    at: "2026-10-17T02:01:00Z",
  },
  {
    target_kind: "object_type",
    target_id: "object-visual-contract",
    action: "added",
    display_name: "采购框架协议",
    owner_label: null,
    before: null,
    after: {
      id: "object-visual-contract",
      display_name: "采购框架协议",
      name: "purchase_agreement",
      description: "与供应商签订的年度采购协议",
      synonyms: [],
      tags: ["采购"],
      extends: null,
      derived_by: [],
      title_property_id: null,
      evidence: [],
    },
    field_changes: [],
    undo_event_id: null,
    undoable_event_ids: [],
    atomic_group_id: null,
    dependent_event_ids: [],
    actor_id: "user-visual-editor",
    actor_display_name: "陆明",
    actor_kind: "human",
    at: "2026-10-17T02:02:00Z",
  },
];

const REVIEW_PUBLISH_ISSUES: PublishIssues = {
  publishable: false,
  issues: [
    {
      target_kind: "object_type",
      target_id: SUPPLIER.id,
      code: "MISSING_LOGICAL_KEY",
      message: "对象 供应商 未指定逻辑键",
      category: "completeness",
    },
  ],
  warnings: [{ code: "UNBOUND", message: "供应商名称尚未绑定数据来源" }],
};

const REVIEW_DRAFT = structuredClone(FIXTURE_DRAFT);
REVIEW_DRAFT.object_types.find((item) => item.id === SUPPLIER.id)!.description = "提供商品或服务的组织";

const REVIEW_SESSION: ModelingSession = {
  id: REVIEW_SESSION_ID,
  workspace_id: WORKSPACE_ID,
  created_by: "user-visual-demo",
  title: "供应商范围修订",
  table_scope: "all",
  base_version_id: "ver-visual-demo-2",
  revision: 7,
  draft: REVIEW_DRAFT,
  draft_sha256: "d".repeat(64),
  base_version_sha256: "2".repeat(64),
  pending_proposal_count: 0,
  unpublished_change_count: REVIEW_UNPUBLISHED_CHANGES.length,
  latest_batch_id: null,
  base_diff: [{
    element_kind: "object_type",
    element_id: SUPPLIER.id,
    label: "供应商",
    change: "updated",
    before: REVIEW_UNPUBLISHED_CHANGES[0].before,
    after: REVIEW_UNPUBLISHED_CHANGES[0].after,
    field_changes: REVIEW_UNPUBLISHED_CHANGES[0].field_changes,
  }],
  graph: {
    workspace_id: WORKSPACE_ID,
    version_id: "",
    version_sha256: "d".repeat(64),
    version_content_sha256: "d".repeat(64),
    normalized_snapshot_sha256: "d".repeat(64),
    nodes: [],
    edges: [],
  },
  material_ids: ["material-visual-guide"],
  task_status: "finished",
  task_detail: "",
  dataagent_topic_id: null,
  dataagent_task_id: null,
  updated_at: "2026-10-17T02:00:00Z",
};

const REVIEW_PREVIEW: PublishPreview = {
  session_revision: 7,
  base_version_id: "ver-visual-demo-2",
  base_version_number: 2,
  current_version_id: "ver-visual-demo-3",
  current_version_number: 3,
  next_version_number: 4,
  current_version_sha256: "3".repeat(64),
  merged_snapshot_sha256: "e".repeat(64),
  merged_model: REVIEW_DRAFT,
  instance_change_sequence: 1,
  affected_instances: [],
  validation: {
    ...FIXTURE_VERSIONS[0].validation,
    warnings: [{ message: "供应商名称尚未绑定数据来源" }],
  },
  changes: REVIEW_SESSION.base_diff,
  labels: { [SUPPLIER.id]: "供应商" },
  impacts: [],
  auto_merged: [],
};

const REVIEW_CONFLICTS: MergeConflict[] = [
  {
    key: `/object_types/${SUPPLIER.id}/description`,
    element_kind: "object_type",
    element_id: SUPPLIER.id,
    element_label: "供应商",
    path: "description",
    kind: "field",
    base: "提供商品的组织",
    latest: "经资质审核的商品供应组织",
    draft: "提供商品或服务的组织",
    allowed: ["latest", "draft", "custom"],
  },
  {
    key: `/object_types/${SUPPLIER.id}/tags`,
    element_kind: "object_type",
    element_id: SUPPLIER.id,
    element_label: "供应商",
    path: "tags",
    kind: "field",
    base: ["采购"],
    latest: ["采购", "资质管理"],
    draft: ["采购", "服务"],
    allowed: ["latest", "draft", "custom", "both"],
  },
];

/** Adds review data while keeping the common workspace API interception. */
export async function mockReviewApi(page: Page, options: { conflicts?: boolean } = {}) {
  await mockMappingsApi(page);
  const base = `/api/v1/workspaces/${WORKSPACE_ID}`;
  const sessionPath = `${base}/sessions/${REVIEW_SESSION_ID}`;
  const comparison: Comparison = {
    left: null,
    right: FIXTURE_VERSIONS[0],
    changes: [
      { path: `/object_types/${SUPPLIER.id}/description`, kind: "changed", before: "提供商品的组织", after: "提供商品或服务的组织" },
      { path: "/properties/service_scope", kind: "added", before: null, after: { name: "供应范围", value_kind: "string" } },
    ],
    impacts: [{ kind: "object_type", id: SUPPLIER.id, label: "供应商" }],
  };
  const responses: Record<string, unknown> = {
    [`${base}/sessions`]: { items: [{ ...REVIEW_SESSION, has_unpublished_changes: true }] },
    [sessionPath]: REVIEW_SESSION,
    [`${sessionPath}/publish-preview`]: REVIEW_PREVIEW,
    [`${sessionPath}/publish-issues`]: REVIEW_PUBLISH_ISSUES,
    [`${sessionPath}/change-events`]: { items: [], next_cursor: null },
    [`${sessionPath}/agent-conversation`]: { messages: [], run: null },
    [`${base}/capabilities`]: { agent_configured: true, model: "demo-model", max_file_mb: 256, connections_configured: true, skills: [] },
    [`${base}/materials`]: { items: [{ id: "material-visual-guide", name: "星河采购业务说明.md", byte_size: 1280, chunk_count: 6, sha256: "b".repeat(64) }] },
    [`${base}/version-comparison`]: comparison,
  };
  await page.route(
    (url) => url.pathname.startsWith("/api/"),
    async (route) => {
      const { pathname, searchParams } = new URL(route.request().url());
      if (pathname === `${sessionPath}/unpublished-changes`) {
        const actorKind = searchParams.get("actor_kind");
        const filtered = actorKind
          ? REVIEW_UNPUBLISHED_CHANGES.filter((item) => item.actor_kind === actorKind)
          : REVIEW_UNPUBLISHED_CHANGES;
        await route.fulfill({
          json: {
            items: filtered,
            next_cursor: null,
            total: filtered.length,
            session_revision: REVIEW_SESSION.revision,
          },
        });
      } else if (pathname === `${sessionPath}/publish-preview` && options.conflicts) {
        await route.fulfill({
          status: 409,
          json: { error: { code: "MERGE_CONFLICTS", message: "合并存在冲突", conflicts: REVIEW_CONFLICTS, current_version_id: "ver-visual-demo-3" } },
        });
      } else if (pathname === `${base}/version-comparison`) {
        const left = FIXTURE_VERSIONS.find((version) => version.version_id === searchParams.get("left_id")) ?? null;
        await route.fulfill({ json: {
          ...comparison,
          left,
          right: FIXTURE_VERSIONS.find((version) => version.version_id === searchParams.get("right_id")) ?? comparison.right,
          changes: left ? comparison.changes : [{ path: `/object_types/${SUPPLIER.id}`, kind: "added", before: null, after: { name: "供应商" } }],
        } });
      } else if (Object.hasOwn(responses, pathname)) {
        await route.fulfill({ json: responses[pathname] });
      } else {
        await route.fallback();
      }
    },
  );
  await mockInstances(page, FIXTURE_DRAFT);
  await mockFocusedReads(page, FIXTURE_DRAFT);
}

export const ELEMENT_DRAFT = structuredClone(FIXTURE_DRAFT);
export const ELEMENTS = {
  object: ELEMENT_DRAFT.object_types.find((item) => item.name === "person")!,
  derived: ELEMENT_DRAFT.object_types.find((item) => item.name === "vip_party")!,
  relation: ELEMENT_DRAFT.link_types.find((item) => item.name === "signer")!,
  metric: ELEMENT_DRAFT.metrics.find((item) => item.name === "vip_party_count")!,
  dataset: ELEMENT_DRAFT.datasets.find((item) => item.name === "contracts")!,
};
ELEMENTS.dataset.columns!.push({ name: "stat_date", physical_type: "date", comment: "每日快照日期" });

const PARTY = ELEMENT_DRAFT.object_types.find((item) => item.name === "party")!;
const PARTY_LEVEL_PROP = ELEMENT_DRAFT.properties.find((p) => p.owner_type_id === PARTY.id && p.name === "level") ?? ELEMENT_DRAFT.properties[0];
export const VISUAL_ACTION_BOUND_ID = "act-visual-update-party-level";
export const VISUAL_ACTION_GLOBAL_ID = "act-visual-register-contract";

export function buildActionDraft(): Draft {
  const draft = structuredClone(ELEMENT_DRAFT);
  draft.actions = [
    {
      id: VISUAL_ACTION_BOUND_ID,
      name: "update_party_level",
      display_name: "调整当事人等级",
      description: "仅审核通过的当事人可调整等级；调整后同步记录生效时间。",
      synonyms: ["升级等级"],
      tags: ["客户治理"],
      target_type_id: PARTY.id,
      parameters: [
        {
          name: "target_level",
          display_name: "目标等级",
          value_kind: "string",
          value_type_id: null,
          required: true,
          description: "新的当事人等级编码",
        },
        {
          name: "reason",
          display_name: "调整原因",
          value_kind: "string",
          value_type_id: null,
          required: false,
          description: "人工复核备注",
        },
      ],
      effects: [
        {
          kind: "set_property",
          property_id: PARTY_LEVEL_PROP.id,
          description: "更新当事人等级为目标等级",
        },
      ],
      evidence: [],
    },
    {
      id: VISUAL_ACTION_GLOBAL_ID,
      name: "register_contract_record",
      display_name: "登记新合同",
      description: "由法务或商务人员登记一份新的生效合同，并关联签署当事人。",
      synonyms: ["新建合同"],
      tags: ["合同流转"],
      target_type_id: null,
      parameters: [
        {
          name: "contract_title",
          display_name: "合同名称",
          value_kind: "string",
          value_type_id: null,
          required: true,
          description: "待登记合同的正式名称",
        },
      ],
      effects: [
        {
          kind: "create_object",
          object_type_id: ELEMENT_DRAFT.object_types.find((o) => o.name === "contract")?.id ?? PARTY.id,
          description: "生成新的合同实体记录",
        },
        {
          kind: "add_link",
          link_type_id: ELEMENTS.relation.id,
          description: "建立合同与签署当事人的关系",
        },
      ],
      evidence: [],
    },
  ];
  return draft;
}

/** Inspector requests reuse the common workspace fixture and never reach a backend. */
export async function mockElementsApi(page: Page, options: { impact?: boolean; withActions?: boolean } = {}) {
  await mockMappingsApi(page);
  const activeDraft = options.withActions ? buildActionDraft() : ELEMENT_DRAFT;
  const base = `/api/v1/workspaces/${WORKSPACE_ID}`;
  const personalSession: ModelingSession = {
    ...REVIEW_SESSION,
    id: "session-visual-personal",
    title: "个人建模会话",
    base_version_id: FIXTURE_WORKSPACE.version_id,
    revision: 1,
    draft: activeDraft,
    pending_proposal_count: 0,
    unpublished_change_count: 0,
    latest_batch_id: null,
    base_diff: [],
    material_ids: [],
  };
  const preview: import("../../src/api/types").MetricPreview = {
    definition_hash: "f".repeat(64),
    context_version: FIXTURE_WORKSPACE.version_id,
    session_revision: null,
    status: "ok",
    value: 1280,
    value_kind: "integer",
    snapshot_dates: [],
    warnings: [],
    total_query: {
      sql: "SELECT COUNT(*) FROM inheritance_demo.parties WHERE level = :level",
      params: { level: "VIP" },
      dialect: "mysql",
      database: "inheritance_demo",
    },
  };
  await page.route(
    (url) => url.pathname.startsWith("/api/"),
    async (route) => {
      const { pathname } = new URL(route.request().url());
      if (pathname === `${base}/versions/${FIXTURE_WORKSPACE.version_id}/presentation`) {
        await route.fulfill({ json: { version: FIXTURE_VERSIONS[0], model: activeDraft } });
      } else if (pathname === `${base}/sessions/personal` || pathname === `${base}/sessions/${personalSession.id}`) {
        await route.fulfill({ json: personalSession });
      } else if (pathname === `/api/v1/workspaces/${WORKSPACE_ID}/metrics/preview`) {
        await route.fulfill({ json: preview });
      } else if (pathname === `${base}/sessions/${personalSession.id}/element-saves/preview`) {
        const impact: import("../../src/api/types").SessionElementSaveImpact = {
          session_revision: personalSession.revision,
          affected_items: options.impact ? [{
            target_kind: "material_object",
            target_id: activeDraft.material_objects.find((item) => item.type_id === ELEMENTS.object.id)!.id,
            expected_target_hash: "1".repeat(64),
            reason: "当前元素修改需要同步此依赖的定义或引用",
          }] : [],
        };
        await route.fulfill({ json: impact });
      } else if (pathname === `${base}/sessions/${personalSession.id}/element-saves`) {
        await route.fulfill({
          json: {
            ...personalSession,
            revision: personalSession.revision + 1,
            unpublished_change_count: 1,
          },
        });
      } else {
        await route.fallback();
      }
    },
  );
  await mockInstances(page, activeDraft);
  await mockFocusedReads(page, activeDraft);
}


export const INSTANCE_TYPE = ELEMENTS.object;
export const INSTANCE_FACT = ELEMENT_DRAFT.material_objects.find((item) => item.type_id === INSTANCE_TYPE.id)!;
export const INSTANCE_LABEL = documentDisplayText(ELEMENT_DRAFT, INSTANCE_FACT);

export const REVIEW_SUPPLIER_ID = SUPPLIER.id;

/** Fixed overview, conversation and document instances share the existing virtual workspace. */
export async function mockCanvasApi(page: Page, options: { emptySession?: boolean } = {}) {
  await mockReviewApi(page);
  const base = `/api/v1/workspaces/${WORKSPACE_ID}`;
  const overview: import("../../src/api/types").WorkspaceOverview = {
    version: { ...FIXTURE_VERSIONS[0], counts: { ...FIXTURE_VERSIONS[0].counts, datasets: ELEMENT_DRAFT.datasets.length } },
    graph: {
      ...FIXTURE_VERSIONS[0],
      nodes: ELEMENT_DRAFT.object_types.map((type) => ({
        id: type.id, kind: "object_type", label: type.display_name || type.name, name: type.name,
        description: type.description, tags: type.tags, attribute_count: effectiveProperties(ELEMENT_DRAFT, type.id).length,
      })),
      edges: [
        ...ELEMENT_DRAFT.link_types.map((link) => ({
          id: link.id, kind: "link_type" as const, label: link.display_name || link.name, name: link.name,
          source: link.source_type_id, target: link.target_type_id, link_type_id: link.id,
          description: link.description, multiplicity: link.multiplicity,
        })),
        ...ELEMENT_DRAFT.object_types.filter((type) => type.extends).map((type) => ({
          id: `extends:${type.id}`, kind: "extends" as const, label: "继承", name: "extends",
          source: type.id, target: type.extends!,
        })),
      ],
    },
    details: {
      object_count: ELEMENT_DRAFT.material_objects.length,
      link_count: ELEMENT_DRAFT.material_links.length,
      evidence_material_count: 1,
      mapping_count: ELEMENT_DRAFT.mappings.length,
      objects: ELEMENT_DRAFT.material_objects.map((fact) => ({
        id: fact.id, type_id: fact.type_id, display_text: documentDisplayText(ELEMENT_DRAFT, fact),
      })),
      links: ELEMENT_DRAFT.material_links,
      mappings: ELEMENT_DRAFT.mappings.map((mapping) => ({ id: mapping.id, type_id: mapping.type_id, binding_status: "bound" })),
    },
  };
  const responses: Record<string, unknown> = {
    [`${base}/overview`]: overview,
    [`${base}/versions/${FIXTURE_WORKSPACE.version_id}/presentation`]: { version: FIXTURE_VERSIONS[0], model: ELEMENT_DRAFT },
    [`${base}/materials`]: { items: [{ id: "material-visual-guide", name: "星河采购业务说明.md", byte_size: 1280, chunk_count: 6, sha256: "b".repeat(64) }] },
  };
  if (options.emptySession) responses[`${base}/sessions`] = { items: [] };

  await page.route(
    (url) => url.pathname.startsWith("/api/"),
    async (route) => {
      const { pathname } = new URL(route.request().url());
      if (Object.hasOwn(responses, pathname)) await route.fulfill({ json: responses[pathname] });
      else await route.fallback();
    },
  );
  await mockInstances(page, ELEMENT_DRAFT);
  await mockFocusedReads(page, ELEMENT_DRAFT);
}


async function mockFocusedReads(page: Page, draft: Draft) {
  await page.route(url => url.pathname.includes(`/api/v1/workspaces/${WORKSPACE_ID}`) && (/\/catalog$/.test(url.pathname) || /\/types\/[^/]+\/(presentation|document-context)$/.test(url.pathname)), async route => {
    const url = new URL(route.request().url());
    const version_id = url.searchParams.get("version_id") ?? FIXTURE_WORKSPACE.version_id;
    const envelope = { workspace_id: WORKSPACE_ID, version_id };
    if (url.pathname.endsWith("/document-context")) return route.fulfill({ json: { ...envelope, material_objects: draft.material_objects, material_links: draft.material_links } });
    if (url.pathname.endsWith("/presentation")) return route.fulfill({ json: { ...envelope, representation: "element-1", complete: false, model: draft } });
    const kind = url.searchParams.get("kind") ?? "object_type";
    const collections = { object_type: draft.object_types, link_type: draft.link_types, metric: draft.metrics, dataset: draft.datasets, action: draft.actions ?? [] };
    const values = collections[kind as keyof typeof collections] ?? [];
    const q = url.searchParams.get("q")?.toLowerCase() ?? "";
    const items = values.filter(item => JSON.stringify(item).toLowerCase().includes(q)).map(item => {
      const base = { id: item.id, kind, name: item.name, display_name: item.display_name ?? null, description: item.description, tags: "tags" in item ? item.tags : [] };
      if (kind === "object_type" && "extends" in item) {
        const mapping = objectMapping(draft, item);
        const parent = draft.object_types.find(o => o.id === item.extends);
        return { ...base, parent, property_count: effectiveProperties(draft,item.id).length, link_count: effectiveLinks(draft,item.id).length, mapping_state: mapping.state, mapping_label: mapping.label, document_instance_count: draft.material_objects.filter(o => isA(draft, o.type_id, item.id)).length };
      }
      if (kind === "action" && "parameters" in item) {
        return { ...base, target: item.target_type_id ? draft.object_types.find(o => o.id === item.target_type_id) ?? null : null, parameter_count: item.parameters.length, effect_count: item.effects.length };
      }
      if ("source_type_id" in item) return { ...base, source: draft.object_types.find(o=>o.id===item.source_type_id), target: draft.object_types.find(o=>o.id===item.target_type_id), multiplicity: item.multiplicity, verbalizes: item.verbalizes, source_role_name: item.source_role_name, target_role_name: item.target_role_name };
      if ("source_kind" in item) return { ...base, source_kind: item.source_kind, column_count: item.columns?.length };
      return { ...base, metric_kind: "kind" in item ? item.kind : undefined, dataset_name: "dataset_id" in item ? draft.datasets.find(d=>d.id===item.dataset_id)?.name : null };
    });
    return route.fulfill({ json: { ...envelope, items, total: items.length, next_cursor: null, tags: [], counts: { object_types: draft.object_types.length, value_types: draft.value_types.length, link_types: draft.link_types.length, metrics: draft.metrics.length, datasets: draft.datasets.length, actions: (draft.actions ?? []).length } } });
  });
}
