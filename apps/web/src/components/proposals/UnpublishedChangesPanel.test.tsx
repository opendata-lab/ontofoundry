import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { catalogApi, modelingApi, proposalsApi } from "../../api/client";
import type { DraftIssue, ModelingSession, UnpublishedChange } from "../../api/types";
import { useUnpublishedChanges, type UnpublishedChangesState } from "../../hooks/useUnpublishedChanges";
import { modelingSession } from "../../test/apiRecords";
import { renderWithProviders } from "../../test/renderWithProviders";
import { UnpublishedChangesPanel } from "./UnpublishedChangesPanel";

vi.mock("../../api/client", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../api/client")>();
  return {
    ...original,
    catalogApi: { ...original.catalogApi, connections: vi.fn() },
    modelingApi: {
      ...original.modelingApi,
      materials: vi.fn(),
      unpublishedChanges: vi.fn(),
      publishIssues: vi.fn(),
    },
    proposalsApi: { ...original.proposalsApi, changeEvents: vi.fn() },
  };
});

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(catalogApi.connections).mockResolvedValue({ items: [] });
  vi.mocked(modelingApi.materials).mockResolvedValue({
    items: [
      {
        id: "mat-1",
        name: "星河采购说明.md",
        origin: "upload",
        sha256: "a".repeat(64),
        byte_size: 400,
        chunk_count: 1,
        created_at: "2026-12-01T00:00:00Z",
      },
    ],
  });
  vi.mocked(proposalsApi.changeEvents).mockResolvedValue({ items: [], next_cursor: null });
});

afterEach(cleanup);

function makeChange(overrides: Partial<UnpublishedChange> = {}): UnpublishedChange {
  return {
    target_kind: "object_type",
    target_id: "obj-supplier",
    action: "updated",
    display_name: "供应商",
    owner_label: null,
    before: {
      id: "obj-supplier",
      name: "supplier",
      display_name: "供应商",
      description: "提供商品的组织",
      synonyms: [],
      tags: [],
      extends: null,
      derived_by: [],
      title_property_id: null,
      evidence: [],
    } as never,
    after: {
      id: "obj-supplier",
      name: "supplier",
      display_name: "供应商",
      description: "提供商品或服务的组织",
      synonyms: [],
      tags: [],
      extends: null,
      derived_by: [],
      title_property_id: null,
      evidence: [
        {
          kind: "material",
          id: "ev-mat-1",
          material_id: "mat-1",
          material_sha256: "a".repeat(64),
          locator: { line_start: 10, line_end: 12, heading: "供应商定义" },
          quote: "供应商提供商品或服务",
        },
      ],
    } as never,
    field_changes: [{ path: "description", before: "提供商品的组织", after: "提供商品或服务的组织" }],
    undo_event_id: "event-1",
    undoable_event_ids: ["event-1"],
    atomic_group_id: null,
    dependent_event_ids: [],
    actor_id: "u1",
    actor_display_name: "林晓",
    actor_kind: "agent",
    at: "2026-12-01T10:00:00Z",
    ...overrides,
  };
}

function makeState(overrides: Partial<UnpublishedChangesState> = {}): UnpublishedChangesState {
  return {
    items: [makeChange()],
    total: 1,
    unfilteredTotal: 1,
    loadedRevision: 3,
    nextCursor: null,
    actorFilter: "all",
    setActorFilter: vi.fn(),
    error: "",
    itemErrors: {},
    publishIssues: { publishable: true, issues: [], warnings: [] },
    issuesError: "",
    undoingEventId: null,
    busy: false,
    loading: false,
    loadingMore: false,
    issuesLoading: false,
    reload: vi.fn(),
    recheck: vi.fn(),
    loadMore: vi.fn(),
    undo: vi.fn().mockResolvedValue(null),
    ...overrides,
  };
}

function makeSession(): ModelingSession {
  return modelingSession({ id: "s1", workspace_id: "w1", revision: 3 });
}

describe("UnpublishedChangesPanel", () => {
  it("shows per-element diffs, actor, evidence popover, and undo button only when undoable", async () => {
    const undoable = makeChange();
    const nonUndoable = makeChange({
      target_id: "obj-legacy",
      display_name: "采购单",
      after: { id: "obj-legacy", name: "purchase_order", display_name: "采购单", description: "采购单据", evidence: [] } as never,
      before: null,
      action: "added",
      field_changes: [],
      undo_event_id: null,
      undoable_event_ids: [],
      actor_kind: "human",
      actor_display_name: "陆明",
    });
    const session = makeSession();
    const state = makeState({
      items: [undoable, nonUndoable],
      total: 2,
    });

    renderWithProviders(<UnpublishedChangesPanel session={session} unpublished={state} running={false} />);

    expect(screen.getByText("智能体 · 林晓")).toBeInTheDocument();
    expect(screen.getByText("人工 · 陆明")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "撤销 供应商" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "撤销 采购单" })).toBeNull();

    // Evidence popover enriches material name from workspace materials.
    await waitFor(() => expect(modelingApi.materials).toHaveBeenCalledWith("w1"));
    fireEvent.click(screen.getByRole("button", { name: "查看 供应商 的证据（1 条）" }));
    expect(await screen.findByText("星河采购说明.md")).toBeInTheDocument();
    expect(screen.getByText("供应商提供商品或服务")).toBeInTheDocument();
  });

  it("displays undo feedback with cascaded target summary and displays UNDO_BLOCKED errors", async () => {
    const supplier = makeChange({ dependent_event_ids: ["event-prop"] });
    const prop = makeChange({
      target_kind: "property",
      target_id: "prop-scope",
      display_name: "供应范围",
      owner_label: "供应商",
      action: "added",
      before: null,
      after: { id: "prop-scope", owner_type_id: "obj-supplier", name: "service_scope", display_name: "供应范围", value_kind: "string", evidence: [] } as never,
      field_changes: [],
      undo_event_id: "event-prop",
      undoable_event_ids: ["event-prop"],
    });
    const session = makeSession();
    const undo = vi.fn().mockResolvedValue({
      session,
      undone_event_ids: ["event-1", "event-prop"],
      undone_targets: [
        { target_kind: "object_type", target_id: "obj-supplier" },
        { target_kind: "property", target_id: "prop-scope" },
      ],
    });
    const state = makeState({ items: [supplier, prop], total: 2, undo });

    const { rerender } = renderWithProviders(
      <UnpublishedChangesPanel session={session} unpublished={state} running={false} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "撤销 供应商" }));
    await waitFor(() => expect(undo).toHaveBeenCalledWith(supplier));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "已撤销「供应商」，同时级联撤销：供应范围（共 2 条变更）",
    );

    rerender(
      <UnpublishedChangesPanel
        session={session}
        unpublished={makeState({
          items: [supplier, prop],
          total: 2,
          itemErrors: {
            "obj-supplier": {
              message: "无法撤销：被「供应范围」依赖，请先撤销对应修改",
              blockers: [
                {
                  target_kind: "property",
                  target_id: "prop-scope",
                  display_name: "供应范围",
                  event_id: "event-prop",
                  reason: "依赖所属对象",
                },
              ],
            },
          },
        })}
        running={false}
      />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent("无法撤销：被「供应范围」依赖，请先撤销对应修改");
    expect(screen.getByRole("button", { name: "定位「供应范围」" })).toBeInTheDocument();
  });

  it("opens detail modal reusing FieldDiff, ReviewEvidence, and ElementChangeHistory", async () => {
    const item = makeChange();
    const session = makeSession();
    renderWithProviders(
      <UnpublishedChangesPanel session={session} unpublished={makeState({ items: [item] })} running={false} />,
    );

    fireEvent.click(screen.getByText("提供商品或服务的组织"));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("heading", { name: "字段差异" })).toBeInTheDocument();
    expect(within(dialog).getByRole("heading", { name: "材料证据" })).toBeInTheDocument();
    expect(within(dialog).getByRole("heading", { name: "修改记录" })).toBeInTheDocument();
    expect(proposalsApi.changeEvents).toHaveBeenCalledWith("w1", "s1", { target_id: "obj-supplier", limit: 20 });
  });

  it("renders pre-publish issues tab and lets clicking an issue inspect the target element", () => {
    const issue: DraftIssue = {
      target_kind: "object_type",
      target_id: "obj-supplier",
      code: "MISSING_LOGICAL_KEY",
      message: "对象 供应商 未指定逻辑键",
      category: "completeness",
    };
    const onInspect = vi.fn();
    const state = makeState({
      publishIssues: {
        publishable: false,
        issues: [issue],
        warnings: [{ code: "UNBOUND", message: "属性 供应范围 尚未绑定列" }],
      },
    });

    renderWithProviders(
      <UnpublishedChangesPanel
        session={makeSession()}
        unpublished={state}
        running={false}
        onInspect={onInspect}
      />,
    );

    // Inline issue badge and pre-publish issue alert bar appear on the changes list too.
    expect(screen.getByText("待完善")).toBeInTheDocument();
    expect(screen.getByText("发布前问题 · 1 项")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /定位修复/ }));
    expect(onInspect).toHaveBeenCalledWith("object_type", "obj-supplier");

    fireEvent.click(screen.getByRole("tab", { name: /发布前问题/ }));
    expect(screen.getByText("1 项发布前问题待处理")).toBeInTheDocument();
    expect(screen.getByText("对象 供应商 未指定逻辑键")).toBeInTheDocument();
    expect(screen.getByText("属性 供应范围 尚未绑定列")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "供应商" }));
    expect(onInspect).toHaveBeenCalledTimes(2);
    expect(onInspect).toHaveBeenLastCalledWith("object_type", "obj-supplier");
  });

  it("hides undo actions in read-only mode", () => {
    renderWithProviders(
      <UnpublishedChangesPanel
        session={makeSession()}
        unpublished={makeState()}
        running={false}
        canEdit={false}
      />,
    );
    expect(screen.queryByRole("button", { name: "撤销 供应商" })).toBeNull();
  });

  it("renders value_type changes as reviewable cards with undo and routes value_type issues to inspect", () => {
    const valueTypeChange = makeChange({
      target_kind: "value_type",
      target_id: "vt-order-status",
      display_name: "订单状态",
      action: "added",
      before: null,
      after: {
        id: "vt-order-status",
        name: "order_status",
        display_name: "订单状态",
        value_kind: "string",
        description: "订单流转状态枚举",
      } as never,
      field_changes: [],
      undo_event_id: "ev-vt-1",
      undoable_event_ids: ["ev-vt-1"],
    });
    const onInspect = vi.fn();
    const state = makeState({
      items: [valueTypeChange],
      total: 1,
      unfilteredTotal: 1,
      publishIssues: {
        publishable: false,
        issues: [
          {
            code: "VALUE_TYPE_INVALID",
            message: "值类型 订单状态 缺少说明",
            target_kind: "value_type",
            element_id: "vt-order-status",
          },
        ],
        warnings: [],
      },
    });

    renderWithProviders(
      <UnpublishedChangesPanel
        session={makeSession()}
        unpublished={state}
        running={false}
        onInspect={onInspect}
      />,
    );

    expect(
      within(screen.getByLabelText("修改分类")).getByRole("button", { name: "值类型 1" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "撤销 订单状态" })).toBeEnabled();

    fireEvent.click(screen.getByRole("tab", { name: /发布前问题/ }));
    expect(screen.getByText("值类型 订单状态 缺少说明")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "订单状态" }));
    expect(onInspect).toHaveBeenCalledWith("value_type", "vt-order-status");
  });

  it("disables undo button while unpublished changes are refreshing or revision lags behind session", () => {
    const { rerender } = renderWithProviders(
      <UnpublishedChangesPanel
        session={makeSession()}
        unpublished={makeState({ loading: true })}
        running={false}
      />,
    );
    expect(screen.getByRole("button", { name: "撤销 供应商" })).toBeDisabled();

    rerender(
      <UnpublishedChangesPanel
        session={makeSession()}
        unpublished={makeState({ loading: false, loadedRevision: 2 })}
        running={false}
      />,
    );
    expect(screen.getByRole("button", { name: "撤销 供应商" })).toBeDisabled();
  });

  it("never shows green publishable status when publish-issues is loading or failed", () => {
    const { rerender } = renderWithProviders(
      <UnpublishedChangesPanel
        session={makeSession()}
        unpublished={makeState({ publishIssues: null, issuesLoading: true })}
        running={false}
      />,
    );
    fireEvent.click(screen.getByRole("tab", { name: /发布前问题/ }));
    expect(screen.queryByText("当前草稿满足发布条件")).toBeNull();
    expect(screen.getAllByText("正在检查发布前问题…").length).toBeGreaterThan(0);

    // Initial check failed.
    rerender(
      <UnpublishedChangesPanel
        session={makeSession()}
        unpublished={makeState({ publishIssues: null, issuesLoading: false, issuesError: "服务暂时不可用" })}
        running={false}
      />,
    );
    expect(screen.queryByText("当前草稿满足发布条件")).toBeNull();
    expect(screen.getByText("发布前检查失败")).toBeInTheDocument();
    expect(screen.getByText("服务暂时不可用")).toBeInTheDocument();

    // Retry failed after a previous publishable=true snapshot.
    rerender(
      <UnpublishedChangesPanel
        session={makeSession()}
        unpublished={makeState({
          publishIssues: { publishable: true, issues: [], warnings: [] },
          issuesLoading: false,
          issuesError: "网络超时",
        })}
        running={false}
      />,
    );
    expect(screen.queryByText("当前草稿满足发布条件")).toBeNull();
    expect(screen.getByText("发布前检查失败")).toBeInTheDocument();
  });

  it("refreshes the session and re-enables undo when unpublished changes returns a newer revision, and refreshes session on recheck", async () => {
    const item = makeChange();
    vi.mocked(modelingApi.unpublishedChanges).mockResolvedValue({
      items: [item],
      next_cursor: null,
      total: 1,
      session_revision: 4,
    });
    vi.mocked(modelingApi.publishIssues).mockResolvedValue({
      publishable: true,
      issues: [],
      warnings: [],
    });

    const refreshSession = vi.fn();
    function Harness() {
      const [session, setSession] = useState<ModelingSession>(() =>
        modelingSession({ id: "s1", workspace_id: "w1", revision: 3 }),
      );
      const onStale = () => {
        refreshSession();
        setSession((prev) => ({ ...prev, revision: 4 }));
      };
      const unpublished = useUnpublishedChanges(session, setSession, onStale);
      return <UnpublishedChangesPanel session={session} unpublished={unpublished} running={false} />;
    }

    renderWithProviders(<Harness />);

    await waitFor(() => expect(refreshSession).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByRole("button", { name: "撤销 供应商" })).toBeEnabled());

    // Clicking 「重新检查」 in the publish-issues tab also refreshes the session.
    fireEvent.click(screen.getByRole("tab", { name: /发布前问题/ }));
    fireEvent.click(screen.getByRole("button", { name: /重新检查/ }));
    await waitFor(() => expect(refreshSession).toHaveBeenCalledTimes(2));
  });
});
