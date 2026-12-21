import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { modelingApi } from "../api/client";
import type { ModelingSession, Workspace } from "../api/types";
import { modelingSession, workspace } from "../test/apiRecords";
import { renderWithProviders } from "../test/renderWithProviders";
import type { AgentConversationElement } from "../types/agent-conversation";
import { BuilderPage } from "./BuilderPage";

const context = vi.hoisted(() => ({
  workspace: {} as Workspace,
  reload: vi.fn(),
  reloadUnpublished: vi.fn(),
  setError: vi.fn(),
  model: {} as Record<string, unknown>,
  unpublished: {} as Record<string, unknown>,
}));

vi.mock("../hooks/useWorkspaceContext", () => ({
  useWorkspaceContext: () => ({ workspace: context.workspace }),
}));
vi.mock("../hooks/usePageTab", () => ({ usePageTab: vi.fn() }));
vi.mock("../hooks/useModeling", () => ({
  useModeling: () => context.model,
}));
vi.mock("../hooks/useUnpublishedChanges", () => ({
  useUnpublishedChanges: () => context.unpublished,
}));
vi.mock("../components/ModelResults", () => ({
  ModelResults: () => null,
}));
vi.mock("../api/client", () => ({
  modelingApi: {
    capabilities: vi.fn().mockResolvedValue({
      agent_configured: true,
      model: "DataAgent",
      max_file_mb: 256,
      connections_configured: false,
      skills: [],
    }),
    upload: vi.fn(),
    abandon: vi.fn(),
    get: vi.fn(),
  },
  ApiError: class extends Error {},
}));

function session(): ModelingSession {
  return modelingSession({ title: "Session" });
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  context.workspace = workspace({ name: "Test", slug: "test" });
  context.model = {
    session: session(),
    sessionId: "s1",
    createdSessionId: null,
    setSession: vi.fn(),
    sessions: [],
    error: "",
    setError: context.setError,
    select: vi.fn(),
    clear: vi.fn(),
    create: vi.fn(),
    ensure: vi.fn().mockResolvedValue(session()),
    reload: context.reload,
  };
  context.unpublished = {
    items: [],
    total: 0,
    unfilteredTotal: 0,
    loadedRevision: 1,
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
    reload: context.reloadUnpublished,
    recheck: vi.fn(),
    loadMore: vi.fn(),
    undo: vi.fn(),
  };
});

afterEach(cleanup);

// The page is ready once it has read the workspace's capabilities.
const ready = () => waitFor(() => expect(modelingApi.capabilities).toHaveBeenCalled());

it("reloads the session after an agent error and configures attachments on the conversation element", async () => {
  const { container } = renderWithProviders(
    <MemoryRouter>
      <BuilderPage />
    </MemoryRouter>,
  );
  const conversation = container.querySelector("dataagent-conversation");
  expect(conversation).not.toBeNull();
  const conversationElement = conversation as AgentConversationElement;
  expect(conversationElement.endpoint).toBe(
    "/api/v1/workspaces/w1/sessions/s1/agent-conversation",
  );
  expect(conversationElement.endpointResolver).toBeTypeOf("function");
  expect(conversationElement.transportFactory).toBeTypeOf("function");
  expect(conversationElement.showAttachments).toBe(true);
  expect(conversation?.hasAttribute("transportFactory")).toBe(false);
  expect(conversation?.hasAttribute("endpointResolver")).toBe(false);

  await act(async () => {
    conversation?.dispatchEvent(
      new CustomEvent("dataagent-error", {
        detail: {
          code: "transport_unreachable",
          message: "DataAgent unavailable",
          hint: "retry later",
        },
      }),
    );
  });

  await waitFor(() => expect(context.reload).toHaveBeenCalledTimes(1));
  expect(context.setError).toHaveBeenCalledWith(
    "DataAgent unavailable（retry later）",
  );
  expect(screen.getByRole("heading", { name: "Session" })).toBeInTheDocument();
});

it("sends messages without legacy chat/model mode metadata and reloads unpublished changes on completion", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(JSON.stringify({ task_id: "t-1", status: "running" }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    }),
  );
  vi.stubGlobal("fetch", fetchMock);
  try {
    const { container } = renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
    await ready();
    const conversation = container.querySelector("dataagent-conversation") as AgentConversationElement;
    const transport = conversation.transportFactory!("/api/v1/workspaces/w1/sessions/s1/agent-conversation");
    expect(transport.uploadFiles).toBeTypeOf("function");
    expect(transport.readFile).toBeTypeOf("function");

    await act(async () => { await transport.sendMessage({ content: "只建采购订单" }); });
    const body = JSON.parse(fetchMock.mock.calls.at(-1)![1].body as string);
    expect(body.content).toBe("只建采购订单");
    expect(body.metadata).toBeUndefined();

    await act(async () => {
      conversation.dispatchEvent(
        new CustomEvent("dataagent-complete", {
          detail: { taskId: "t-1", status: "finished" },
        }),
      );
    });
    expect(context.reload).toHaveBeenCalled();
    expect(context.reloadUnpublished).toHaveBeenCalled();
  } finally {
    vi.unstubAllGlobals();
  }
});

it("removes the legacy chat/model mode selector from the builder toolbar", async () => {
  renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  expect(screen.queryByRole("button", { name: "选择会话模式" })).toBeNull();
  expect(screen.queryByText(/日常模式/)).toBeNull();
  expect(screen.queryByText(/模式已固定/)).toBeNull();
});

it("points an unconfigured DataAgent at the deployment admin, not workspace settings", async () => {
  vi.mocked(modelingApi.capabilities).mockResolvedValueOnce({
    agent_configured: false,
    model: "DataAgent",
    max_file_mb: 256,
    connections_configured: false,
    skills: [],
  });
  const { container } = renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  expect(await screen.findByText("DataAgent 建模服务未配置，请联系部署管理员")).toBeInTheDocument();
  expect(screen.queryByText(/空间设置/)).toBeNull();
  const el = container.querySelector("dataagent-conversation") as AgentConversationElement;
  expect(el.beforeSend!({ content: "建模", settings: {}, attachments: [] })).toBe(false);
});

it("offers two permission modes (plan / acceptEdits) defaulting to plan with uploadBeforeConversation enabled", async () => {
  const { container } = renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  const el = container.querySelector("dataagent-conversation") as AgentConversationElement;
  expect(el.composerConfig).toEqual({
    permissionModes: expect.any(Array),
    permissionMode: "plan",
    uploadBeforeConversation: true,
  });
  expect(el.composerConfig?.permissionModes?.map((m) => [m.value, m.label])).toEqual([
    ["plan", "计划"],
    ["acceptEdits", "自动写入"],
  ]);
});

it("keeps the picker when a new session is created by its first send or upload", async () => {
  context.model.session = null;
  context.model.sessionId = null;
  context.model.createdSessionId = null;
  const { container, rerender } = renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  const el = container.querySelector("dataagent-conversation") as AgentConversationElement;
  const before = el.composerConfig;
  expect(before).toEqual({
    permissionModes: expect.any(Array),
    permissionMode: "plan",
    uploadBeforeConversation: true,
  });

  context.model.session = session();
  context.model.sessionId = "s1";
  context.model.createdSessionId = "s1";
  rerender(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  expect(el.composerConfig).toBe(before);
});

it("resets the picker to plan when opening an unexecuted historical session from a blank view", async () => {
  context.model.session = null;
  context.model.sessionId = null;
  context.model.createdSessionId = null;
  const { container, rerender } = renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  const el = container.querySelector("dataagent-conversation") as AgentConversationElement;
  const before = el.composerConfig;

  context.model.session = { ...session(), id: "s-hist", dataagent_topic_id: null };
  context.model.sessionId = "s-hist";
  context.model.createdSessionId = null;
  rerender(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  expect(el.composerConfig).not.toBe(before);
  expect(el.composerConfig).toEqual({
    permissionModes: expect.any(Array),
    permissionMode: "plan",
    uploadBeforeConversation: true,
  });
});

it("resets the picker to plan when another session is opened", async () => {
  const { container, rerender } = renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  const el = container.querySelector("dataagent-conversation") as AgentConversationElement;
  const before = el.composerConfig;

  context.model.session = { ...session(), id: "s2", dataagent_topic_id: "topic-2" };
  context.model.sessionId = "s2";
  rerender(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  expect(el.composerConfig).not.toBe(before);
  expect(el.composerConfig).toEqual({
    permissionModes: expect.any(Array),
    permissionMode: "plan",
    uploadBeforeConversation: true,
  });
});

it("leaves dataagent-plan-open unclaimed so plans expand inside the conversation card", async () => {
  const { container } = renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  const el = container.querySelector("dataagent-conversation") as AgentConversationElement;
  const event = new CustomEvent("dataagent-plan-open", {
    cancelable: true,
    detail: {
      title: "星河采购建模计划",
      body: "## 步骤\n1. 新建对象 **供应商**",
      markdown: "# 星河采购建模计划\n\n## 步骤\n1. 新建对象 **供应商**",
      requestId: "plan-1",
    },
  });
  act(() => { el.dispatchEvent(event); });
  expect(event.defaultPrevented).toBe(false);
  expect(screen.queryByRole("toolbar", { name: "计划" })).toBeNull();
  expect(screen.queryByRole("heading", { name: "星河采购建模计划" })).toBeNull();
});

it("clears the current selection on new session without creating an empty session upfront", async () => {
  renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  fireEvent.click(screen.getByRole("button", { name: "新建会话" }));
  expect(context.model.clear).toHaveBeenCalledTimes(1);
  expect(context.model.create).not.toHaveBeenCalled();
});

it("uses the SDK composer alone, without a configuration sidebar, scenario box or page send button", async () => {
  const { container } = renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  expect(screen.queryByRole("heading", { name: "构建配置" })).toBeNull();
  expect(screen.queryByRole("button", { name: "选择数据表…" })).toBeNull();
  expect(screen.queryByText("点击或拖拽文件至此上传")).toBeNull();
  expect(screen.queryByRole("textbox", { name: "业务场景描述" })).toBeNull();
  expect(screen.queryByRole("button", { name: "发送" })).toBeNull();
  expect(container.querySelector('[slot="composer-actions"]')).toBeNull();
  expect(container.querySelector("dataagent-conversation")!.className).not.toContain("send-button");
});

it.each([
  ["viewer member", { role: "viewer" as const, is_public: false, visibility: "member" as const }],
  ["public non-member", { role: null, is_public: true, visibility: "public" as const }],
])("disables editing and conversation sending for %s", async (_label, patch) => {
  context.workspace = workspace(patch);
  context.model.session = session();

  const { container } = renderWithProviders(
    <MemoryRouter>
      <BuilderPage />
    </MemoryRouter>,
  );
  await ready();

  expect(screen.queryByRole("button", { name: "新建会话" })).toBeNull();
  expect(screen.queryByRole("button", { name: "放弃会话" })).toBeNull();
  expect(screen.queryByRole("button", { name: "发布预览" })).toBeNull();
  expect(screen.getByRole("button", { name: "历史会话" })).toBeInTheDocument();

  const conversation = container.querySelector("dataagent-conversation") as AgentConversationElement;
  expect(conversation).toHaveAttribute("disabled");
  expect(conversation).toHaveAttribute("placeholder", "只读模式下不可发送消息");
  expect(conversation.beforeSend?.({ text: "hello" } as never)).toBe(false);
});

it("always renders the two-column splitter and restores valid stored widths", async () => {
  const tokens = {
    "--builder-conversation-min-width": "360px",
    "--builder-results-min-width": "340px",
    "--builder-results-default-width": "360px",
    "--builder-results-max-width": "65%",
    "--space-md": "16px",
  };
  for (const [name, value] of Object.entries(tokens)) document.documentElement.style.setProperty(name, value);
  const measured = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({ width: 1200 } as DOMRect);
  localStorage.setItem("ontofoundry.builder.results.width", "440");
  const { container } = renderWithProviders(
    <MemoryRouter>
      <BuilderPage />
    </MemoryRouter>,
  );
  await ready();
  expect(screen.getByRole("separator")).toBeInTheDocument();
  const panels = container.querySelectorAll<HTMLElement>(".builder-splitter > .ant-splitter-panel");
  expect(panels).toHaveLength(2);
  expect(panels[1].style.flexBasis).toBe("440px");

  cleanup();
  localStorage.setItem("ontofoundry.builder.results.width", "120");
  const fallback = renderWithProviders(
    <MemoryRouter>
      <BuilderPage />
    </MemoryRouter>,
  );
  await ready();
  expect(fallback.container.querySelectorAll<HTMLElement>(".builder-splitter > .ant-splitter-panel")[1].style.flexBasis).toBe("360px");
  measured.mockRestore();
  for (const name of Object.keys(tokens)) document.documentElement.style.removeProperty(name);
});

it("clamps a width saved on a wider screen to the measured area", async () => {
  const tokens = {
    "--builder-conversation-min-width": "360px",
    "--builder-results-min-width": "340px",
    "--builder-results-default-width": "360px",
    "--builder-results-max-width": "65%",
    "--space-md": "16px",
  };
  for (const [name, value] of Object.entries(tokens)) document.documentElement.style.setProperty(name, value);
  // 1000px area: 65% is 650, but the conversation keeps 360 and the bar 16, so 624 is the limit.
  const measured = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({ width: 1000 } as DOMRect);
  localStorage.setItem("ontofoundry.builder.results.width", "1600");
  const { container } = renderWithProviders(
    <MemoryRouter>
      <BuilderPage />
    </MemoryRouter>,
  );
  await ready();
  expect(container.querySelectorAll<HTMLElement>(".builder-splitter > .ant-splitter-panel")[1].style.flexBasis).toBe("624px");
  measured.mockRestore();
  for (const name of Object.keys(tokens)) document.documentElement.style.removeProperty(name);
});

it("shows base version, pending badge, and enables publish preview using unfiltered total", async () => {
  context.workspace = workspace({ name: "Test", slug: "test", version_id: "ver-3", current_version: 3 });
  context.model.session = modelingSession({ title: "采购与供应商修订", base_version_id: "ver-3", unpublished_change_count: 0 });
  context.unpublished = {
    ...context.unpublished,
    total: 0,
    unfilteredTotal: 2,
    actorFilter: "human",
  };
  renderWithProviders(<MemoryRouter><BuilderPage /></MemoryRouter>);
  await ready();
  expect(screen.getByRole("heading", { name: "采购与供应商修订" })).toBeInTheDocument();
  expect(screen.getByText("基于 v3")).toBeInTheDocument();
  expect(screen.getByText("2 项待发布")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "历史会话" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "新建会话" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "发布预览" })).toBeEnabled();
});
