import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { modelingApi } from "../api/client";
import type { ModelingSession } from "../api/types";
import { modelingSession, sessionSummary } from "../test/apiRecords";
import { PageTabContext } from "./usePageTab";
import { useModeling } from "./useModeling";

vi.mock("../api/client", () => ({
  modelingApi: { get: vi.fn(), sessions: vi.fn(), create: vi.fn() },
}));
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const session = (id: string) =>
  modelingSession({ id, workspace_id: "w", title: id, revision: 0 });

it.each(["resolve", "reject"])(
  "ignores a previous session's late %s after navigation",
  async (outcome) => {
    let resolveOld!: (value: ModelingSession) => void;
    let rejectOld!: (reason: Error) => void;
    const oldRequest = new Promise<ModelingSession>((resolve, reject) => {
      resolveOld = resolve;
      rejectOld = reject;
    });
    vi.mocked(modelingApi.sessions).mockResolvedValue({ items: [] });
    vi.mocked(modelingApi.get).mockImplementation((_workspace, id) =>
      id === "old" ? oldRequest : Promise.resolve(session(id)),
    );
    const { result } = renderHook(() => useModeling("w"), {
      wrapper: ({ children }) => (
        <MemoryRouter initialEntries={["/?session=old"]}>
          {children}
        </MemoryRouter>
      ),
    });
    act(() => result.current.select("next"));
    await waitFor(() => expect(result.current.session?.id).toBe("next"));
    await act(async () => {
      if (outcome === "resolve") resolveOld(session("old"));
      else rejectOld(new Error("old request failed"));
    });
    expect(result.current.session?.id).toBe("next");
    expect(result.current.error).toBe("");
  },
);

it("does not auto-select a session when the URL has none", async () => {
  vi.mocked(modelingApi.sessions).mockResolvedValue({
    items: [
      sessionSummary({
        id: "s-one",
        title: "电商核心业务本体构建",
        updated_at: "2026-09-22T07:00:00Z",
      }),
      sessionSummary({
        id: "s-two",
        title: "空白会话",
        updated_at: "2026-09-22T08:00:00Z",
      }),
    ],
  });
  vi.mocked(modelingApi.get).mockImplementation((_workspace, id) =>
    Promise.resolve(session(id)),
  );

  const { result } = renderHook(() => useModeling("w"), {
    wrapper: ({ children }) => (
      <MemoryRouter initialEntries={["/"]}>{children}</MemoryRouter>
    ),
  });

  await waitFor(() => expect(result.current.sessions).toHaveLength(2));
  expect(result.current.sessionId).toBeNull();
  expect(result.current.session).toBeNull();
  expect(modelingApi.get).not.toHaveBeenCalled();
});

it("clears the current session to ?session=new without affecting other tabs", async () => {
  vi.mocked(modelingApi.sessions).mockResolvedValue({
    items: [
      sessionSummary({
        id: "s-existing",
        title: "电商核心业务本体构建",
        updated_at: "2026-09-22T07:00:00Z",
      }),
    ],
  });
  vi.mocked(modelingApi.get).mockImplementation((_workspace, id) =>
    Promise.resolve(session(id)),
  );

  const builder = renderHook(() => useModeling("w-shared"), {
    wrapper: ({ children }) => (
      <MemoryRouter initialEntries={["/workspaces/w-shared/builder?session=s-existing&panel=changes"]}>
        {children}
      </MemoryRouter>
    ),
  });

  await waitFor(() => expect(builder.result.current.session?.id).toBe("s-existing"));
  act(() => builder.result.current.clear());
  await waitFor(() => expect(builder.result.current.sessionId).toBeNull());
  expect(builder.result.current.session).toBeNull();

  const delivery = renderHook(() => useModeling("w-shared"), {
    wrapper: ({ children }) => (
      <MemoryRouter initialEntries={["/workspaces/w-shared/delivery"]}>
        {children}
      </MemoryRouter>
    ),
  });
  await waitFor(() => expect(delivery.result.current.sessions).toHaveLength(1));
  act(() => delivery.result.current.select("s-existing"));
  await waitFor(() => expect(delivery.result.current.sessionId).toBe("s-existing"));
  expect(builder.result.current.sessionId).toBeNull();
});

it("promotes only the originating tab via replaceHref and records createdSessionId", async () => {
  vi.mocked(modelingApi.sessions).mockResolvedValue({ items: [] });
  vi.mocked(modelingApi.create).mockResolvedValue(session("s-created"));
  const replaceHref = vi.fn();

  const { result } = renderHook(() => useModeling("w-create"), {
    wrapper: ({ children }) => (
      <MemoryRouter initialEntries={["/workspaces/w-create/builder?session=new"]}>
        <PageTabContext.Provider value={{ active: false, update: vi.fn(), replaceHref }}>
          {children}
        </PageTabContext.Provider>
      </MemoryRouter>
    ),
  });

  await act(async () => {
    await result.current.ensure();
  });
  expect(replaceHref).toHaveBeenCalledWith("/workspaces/w-create/builder?session=s-created");
  expect(result.current.createdSessionId).toBe("s-created");
});
