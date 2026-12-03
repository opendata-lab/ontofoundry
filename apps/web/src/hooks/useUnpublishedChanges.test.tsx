import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, modelingApi } from "../api/client";
import type { UnpublishedChange } from "../api/types";
import { modelingSession } from "../test/apiRecords";
import { useUnpublishedChanges } from "./useUnpublishedChanges";

vi.mock("../api/client", async () => {
  const actual = await vi.importActual<typeof import("../api/client")>("../api/client");
  return {
    ...actual,
    modelingApi: {
      ...actual.modelingApi,
      unpublishedChanges: vi.fn(),
      undoUnpublishedChange: vi.fn(),
      publishIssues: vi.fn(),
    },
  };
});

function change(overrides: Partial<UnpublishedChange> = {}): UnpublishedChange {
  return {
    target_kind: "object_type",
    target_id: "obj-1",
    action: "updated",
    display_name: "供应商",
    owner_label: null,
    before: { id: "obj-1", name: "supplier", display_name: "供应商", description: "旧描述" } as never,
    after: { id: "obj-1", name: "supplier", display_name: "供应商", description: "新描述" } as never,
    field_changes: [{ path: "description", before: "旧描述", after: "新描述" }],
    undo_event_id: "ev-1",
    undoable_event_ids: ["ev-1"],
    atomic_group_id: null,
    dependent_event_ids: [],
    actor_id: "u1",
    actor_display_name: "林晓",
    actor_kind: "agent",
    at: "2026-12-01T10:00:00Z",
    ...overrides,
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(modelingApi.unpublishedChanges).mockResolvedValue({
    items: [change()],
    next_cursor: null,
    total: 1,
    session_revision: 3,
  });
  vi.mocked(modelingApi.publishIssues).mockResolvedValue({
    publishable: true,
    issues: [],
    warnings: [],
  });
});

describe("useUnpublishedChanges", () => {
  it("loads unpublished changes and publish issues for the session", async () => {
    const session = modelingSession({ id: "s1", workspace_id: "w1", revision: 3 });
    const { result } = renderHook(() => useUnpublishedChanges(session, vi.fn(), vi.fn()));

    await waitFor(() => expect(result.current.items).toHaveLength(1));
    expect(result.current.total).toBe(1);
    expect(result.current.publishIssues?.publishable).toBe(true);
    expect(modelingApi.unpublishedChanges).toHaveBeenCalledWith(
      { id: "s1", workspace_id: "w1" },
      { limit: 50 },
    );
    expect(modelingApi.publishIssues).toHaveBeenCalledWith({ id: "s1", workspace_id: "w1" });
  });

  it("supports actor kind filtering and cursor pagination", async () => {
    const first = change({ target_id: "obj-1", display_name: "供应商" });
    const second = change({ target_id: "obj-2", display_name: "采购单" });
    vi.mocked(modelingApi.unpublishedChanges)
      .mockResolvedValueOnce({ items: [first], next_cursor: "obj-1", total: 2 })
      .mockResolvedValueOnce({ items: [second], next_cursor: null, total: 2 })
      .mockResolvedValueOnce({ items: [first], next_cursor: null, total: 1 });

    const session = modelingSession({ id: "s1", workspace_id: "w1", revision: 3 });
    const { result } = renderHook(() => useUnpublishedChanges(session, vi.fn(), vi.fn()));
    await waitFor(() => expect(result.current.items).toHaveLength(1));

    await act(async () => {
      await result.current.loadMore();
    });
    expect(result.current.items).toHaveLength(2);
    expect(modelingApi.unpublishedChanges).toHaveBeenNthCalledWith(
      2,
      { id: "s1", workspace_id: "w1" },
      { limit: 50, cursor: "obj-1" },
    );

    act(() => result.current.setActorFilter("human"));
    await waitFor(() =>
      expect(modelingApi.unpublishedChanges).toHaveBeenCalledWith(
        { id: "s1", workspace_id: "w1" },
        { limit: 50, actor_kind: "human" },
      ),
    );
  });

  it("undoes an unpublished change by undo_event_id and updates the session", async () => {
    const session = modelingSession({ id: "s1", workspace_id: "w1", revision: 3 });
    const updated = modelingSession({ id: "s1", workspace_id: "w1", revision: 4 });
    const onSession = vi.fn();
    vi.mocked(modelingApi.undoUnpublishedChange).mockResolvedValue({
      session: updated,
      undone_event_ids: ["ev-1", "ev-2"],
      undone_targets: [
        { target_kind: "object_type", target_id: "obj-1" },
        { target_kind: "property", target_id: "prop-1" },
      ],
    });

    const { result } = renderHook(() => useUnpublishedChanges(session, onSession, vi.fn()));
    await waitFor(() => expect(result.current.items).toHaveLength(1));

    const outcome = await act(() => result.current.undo(result.current.items[0]));
    expect(modelingApi.undoUnpublishedChange).toHaveBeenCalledWith(
      { id: "s1", workspace_id: "w1", revision: 3 },
      "ev-1",
    );
    expect(onSession).toHaveBeenCalledWith(updated);
    expect(outcome?.undone_event_ids).toEqual(["ev-1", "ev-2"]);
  });

  it("records UNDO_BLOCKED details and message on the item without forcing a stale reload", async () => {
    const session = modelingSession({ id: "s1", workspace_id: "w1", revision: 3 });
    const onStale = vi.fn();
    vi.mocked(modelingApi.undoUnpublishedChange).mockRejectedValue(
      new ApiError("无法撤销：被「供应关系」依赖，请先撤销对应修改", 409, "UNDO_BLOCKED", undefined, {
        code: "UNDO_BLOCKED",
        message: "无法撤销：被「供应关系」依赖，请先撤销对应修改",
        blockers: [
          {
            target_kind: "link_type",
            target_id: "link-1",
            display_name: "供应关系",
            event_id: "ev-link",
            reason: "引用了目标对象",
          },
        ],
      }),
    );

    const { result } = renderHook(() => useUnpublishedChanges(session, vi.fn(), onStale));
    await waitFor(() => expect(result.current.items).toHaveLength(1));

    const outcome = await act(() => result.current.undo(result.current.items[0]));
    expect(outcome).toBeNull();
    expect(onStale).not.toHaveBeenCalled();
    expect(result.current.itemErrors["obj-1"]).toEqual({
      message: "无法撤销：被「供应关系」依赖，请先撤销对应修改",
      blockers: [
        {
          target_kind: "link_type",
          target_id: "link-1",
          display_name: "供应关系",
          event_id: "ev-link",
          reason: "引用了目标对象",
        },
      ],
    });
  });

  it("reloads session on SESSION_REVISION_CHANGED conflict during undo with stale-detail revision", async () => {
    const session = modelingSession({ id: "s1", workspace_id: "w1", revision: 3 });
    const onStale = vi.fn();
    vi.mocked(modelingApi.unpublishedChanges).mockResolvedValue({
      items: [change()],
      next_cursor: null,
      total: 1,
      session_revision: 2,
    });
    vi.mocked(modelingApi.undoUnpublishedChange).mockRejectedValue(
      new ApiError("草稿已更新，请刷新后重试", 409, "SESSION_REVISION_CHANGED"),
    );

    const { result } = renderHook(() => useUnpublishedChanges(session, vi.fn(), onStale));
    await waitFor(() => expect(result.current.items).toHaveLength(1));

    await act(() => result.current.undo(result.current.items[0]));
    // Must send the revision that generated the rendered detail (2), not the newer session.revision (3).
    expect(modelingApi.undoUnpublishedChange).toHaveBeenCalledWith(
      { id: "s1", workspace_id: "w1", revision: 2 },
      "ev-1",
    );
    expect(onStale).toHaveBeenCalledTimes(1);
    expect(result.current.itemErrors["obj-1"]?.message).toBe("内容已更新，请确认后再撤销");
  });

  it("keeps unfilteredTotal intact when filtering by actor yields zero matches", async () => {
    const session = modelingSession({ id: "s1", workspace_id: "w1", revision: 3 });
    vi.mocked(modelingApi.unpublishedChanges)
      .mockResolvedValueOnce({ items: [change()], next_cursor: null, total: 2, session_revision: 3 })
      .mockImplementation(async (_s, params) =>
        params?.actor_kind === "human"
          ? { items: [], next_cursor: null, total: 0, session_revision: 3 }
          : { items: [change()], next_cursor: null, total: 2, session_revision: 3 },
      );

    const { result } = renderHook(() => useUnpublishedChanges(session, vi.fn(), vi.fn()));
    await waitFor(() => expect(result.current.unfilteredTotal).toBe(2));

    act(() => result.current.setActorFilter("human"));
    await waitFor(() => expect(result.current.total).toBe(0));
    expect(result.current.unfilteredTotal).toBe(2);
  });

  it("refreshes the session immediately when unpublishedChanges returns a newer revision and on recheck", async () => {
    const onStale = vi.fn();
    vi.mocked(modelingApi.unpublishedChanges).mockResolvedValue({
      items: [change()],
      next_cursor: null,
      total: 1,
      session_revision: 4,
    });

    const initial = modelingSession({ id: "s1", workspace_id: "w1", revision: 3 });
    const { result, rerender } = renderHook(
      ({ session }) => useUnpublishedChanges(session, vi.fn(), onStale),
      { initialProps: { session: initial } },
    );

    await waitFor(() => expect(result.current.loadedRevision).toBe(4));
    expect(onStale).toHaveBeenCalledTimes(1);

    // Once the refreshed session catches up to revision 4, no further stale refresh is triggered.
    rerender({ session: modelingSession({ id: "s1", workspace_id: "w1", revision: 4 }) });
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(onStale).toHaveBeenCalledTimes(1);

    // Explicit recheck refreshes both the session and the unpublished changes / publish issues.
    const changesCallsBefore = vi.mocked(modelingApi.unpublishedChanges).mock.calls.length;
    const issuesCallsBefore = vi.mocked(modelingApi.publishIssues).mock.calls.length;
    act(() => result.current.recheck());
    expect(onStale).toHaveBeenCalledTimes(2);
    await waitFor(() =>
      expect(vi.mocked(modelingApi.unpublishedChanges).mock.calls.length).toBeGreaterThan(changesCallsBefore),
    );
    await waitFor(() =>
      expect(vi.mocked(modelingApi.publishIssues).mock.calls.length).toBeGreaterThan(issuesCallsBefore),
    );
  });
});
