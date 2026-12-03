import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ModelingSession } from "../api/types";
import type { UnpublishedChangesState } from "../hooks/useUnpublishedChanges";
import { example } from "../test/drafts";
import { renderWithProviders } from "../test/renderWithProviders";
import { ModelResults } from "./ModelResults";

vi.mock("./OntologyGraph", () => ({
  OntologyGraph: ({ graph }: { graph: { nodes: unknown[] } }) => <div data-testid="semantic-graph">{graph.nodes.length}</div>,
}));
vi.mock("./proposals/UnpublishedChangesPanel", () => ({
  UnpublishedChangesPanel: () => <div data-testid="unpublished-changes-panel" />,
}));
afterEach(cleanup);

function session(extra: Partial<ModelingSession> = {}): ModelingSession {
  return {
    id: "s",
    title: "测试",
    workspace_id: "w",
    base_version_id: null,
    revision: 0,
    draft: example("01-basic-sales"),
    graph: { workspace_id: "w", version_id: "", version_sha256: "", nodes: [], edges: [] },
    base_diff: [],
    pending_proposal_count: 0,
    unpublished_change_count: 0,
    latest_batch_id: null,
    result_warnings: [],
    ...extra,
  } as unknown as ModelingSession;
}

function unpublishedState(extra: Partial<UnpublishedChangesState> = {}): UnpublishedChangesState {
  return {
    items: [],
    total: 0,
    unfilteredTotal: 0,
    loadedRevision: 0,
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
    undo: vi.fn(),
    ...extra,
  };
}

const show = (s: ModelingSession | null, unpublished?: UnpublishedChangesState, entry = "/") =>
  renderWithProviders(
    <MemoryRouter initialEntries={[entry]}>
      <ModelResults session={s} unpublished={unpublished} />
    </MemoryRouter>,
  );

describe("modeling results", () => {
  it("counts every kind in the draft and searches within one", () => {
    show(session());
    expect(screen.getByRole("button", { name: "实体 2" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "指标 10" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "数据集 2" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "属性 8" }));
    fireEvent.change(screen.getByRole("searchbox", { name: "搜索模型" }), { target: { value: "region" } });
    expect(screen.getAllByRole("row")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "所在地区" })).toBeInTheDocument();
  });

  it("marks changes against the base version, including deletions, and shows publish issue badges", () => {
    const s = session();
    const customer = s.draft.object_types[0];
    show(
      session({
        base_diff: [
          {
            element_kind: "object_type",
            element_id: customer.id,
            label: customer.display_name || customer.name,
            change: "updated",
            field_changes: [],
            before: null,
            after: null,
          },
          {
            element_kind: "object_type",
            element_id: "gone",
            label: "旧对象",
            change: "deleted",
            field_changes: [],
            before: { name: "old" } as never,
            after: null,
          },
        ],
      }),
      unpublishedState({
        publishIssues: {
          publishable: false,
          issues: [
            {
              target_kind: "object_type",
              target_id: customer.id,
              code: "MISSING_LOGICAL_KEY",
              message: "缺少逻辑键",
              category: "completeness",
            },
          ],
          warnings: [],
        },
      }),
      "/?panel=draft",
    );
    const customerRow = screen.getByRole("button", { name: customer.display_name || customer.name }).closest("tr")!;
    expect(within(customerRow).getByText("已修改")).toBeInTheDocument();
    expect(within(customerRow).getByText("待完善")).toBeInTheDocument();
    expect(within(screen.getByText("旧对象").closest("tr")!).getByText("待删除")).toBeInTheDocument();
  });

  it("draws the draft when the server graph is empty and shows notes from the last run", () => {
    show(session({ result_warnings: ["有 1 张表没有主键"] }));
    expect(screen.getByText("有 1 张表没有主键")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "语义图谱" }));
    expect(screen.getByTestId("semantic-graph")).toHaveTextContent("2");
  });

  it("marks instances that wait for this session's definitions to be published", () => {
    const draft = example("07-instances-and-evidence");
    draft.material_objects = draft.material_objects.map((o, n) => ({ ...o, state: n === 0 ? "staged" : "active" }));
    show(session({ draft }));
    fireEvent.click(screen.getByRole("button", { name: /^文档实例 \d+$/ }));
    expect(screen.getAllByText(/^待发布 · /)).toHaveLength(1);
  });

  it("badges the draft tab only when the draft itself changed while viewing unpublished changes", () => {
    const u = unpublishedState({ total: 2, unfilteredTotal: 2 });
    const view = (s: ModelingSession) => (
      <MemoryRouter>
        <ModelResults session={s} unpublished={u} />
      </MemoryRouter>
    );
    const base = session({ unpublished_change_count: 2, draft_sha256: "a".repeat(64) });
    const { rerender } = renderWithProviders(view(base));
    // A revision bump without draft content changes should not badge the draft tab.
    rerender(view({ ...base, revision: 1 }));
    expect(screen.queryByText("+1")).not.toBeInTheDocument();
    // A draft write changes draft_sha256 and badges the draft tab.
    rerender(view({ ...base, revision: 2, draft_sha256: "b".repeat(64) }));
    expect(screen.getByText("+1")).toBeInTheDocument();
  });

  it("keeps publish enabled using unfiltered total (including staged instances) even when actor filter yields zero", () => {
    const draft = example("07-instances-and-evidence");
    draft.material_objects = draft.material_objects.map((o, n) => ({ ...o, state: n === 0 ? "staged" : "active" }));
    show(
      session({ draft, base_diff: [], unpublished_change_count: 0 }),
      unpublishedState({ total: 0, unfilteredTotal: 1, actorFilter: "human" }),
      "/?panel=draft",
    );
    expect(screen.getByText("1 项待发布")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "发布本体" })).toBeEnabled();
  });

  it("maps legacy ?panel=proposals links to the unpublished changes tab", () => {
    show(session(), unpublishedState(), "/?panel=proposals");
    expect(screen.getByTestId("unpublished-changes-panel")).toBeInTheDocument();
  });

  it("has an honest empty state before generation", () => {
    show(null);
    expect(screen.getByText("暂无构建结果")).toBeInTheDocument();
  });

  it("shows material_link rows with endpoint display names and Chinese binding mode labels for mappings", () => {
    show(session({ draft: example("07-instances-and-evidence") }));
    fireEvent.click(screen.getByRole("button", { name: /^关系实例 \d+$/ }));
    expect(screen.getByRole("button", { name: /RT-0103 → C001/ })).toBeInTheDocument();

    cleanup();
    show(session({ draft: example("06-inheritance") }));
    fireEvent.click(screen.getByRole("button", { name: /^映射 \d+$/ }));
    expect(screen.getAllByText("独立绑定").length).toBeGreaterThan(0);
    expect(screen.getAllByText("共用父对象数据").length).toBeGreaterThan(0);
    expect(screen.queryByText("independent")).not.toBeInTheDocument();
    expect(screen.queryByText("shared_parent")).not.toBeInTheDocument();
  });

  it("enables publish on direct draft changes without requiring a legacy proposal batch", () => {
    show(session({ unpublished_change_count: 3, latest_batch_id: null }));
    expect(screen.getByText("3 项待发布")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "发布本体" })).toBeEnabled();
  });
});
