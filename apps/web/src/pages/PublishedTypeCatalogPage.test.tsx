import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { api, modelingApi } from "../api/client";
import { notifyOntologySaved } from "../lib/elementInspector";
import { modelingSession } from "../test/apiRecords";
import { example } from "../test/drafts";
import { renderWithProviders } from "../test/renderWithProviders";
import { PublishedTypeCatalogPage } from "./PublishedTypeCatalogPage";

vi.mock("../hooks/useWorkspaceContext", () => ({ useWorkspaceContext: () => ({ workspace: { id: "w", version_id: "v7", role: "admin" }, refresh: vi.fn() }) }));
vi.mock("../api/client", async original => {
  const module = await original<typeof import("../api/client")>();
  return { ...module, api: { ...module.api, catalog: vi.fn(), presentation: vi.fn(), elementPresentation: vi.fn() }, modelingApi: { ...module.modelingApi, snapshot: vi.fn(), personal: vi.fn() } };
});
const summary = { workspace_id: "w", version_id: "v7", counts: { object_types: 30, value_types: 0, link_types: 0, metrics: 0, datasets: 0 }, tags: [], total: 30, next_cursor: "page-two", items: [{ id: "star-order", kind: "object_type", name: "fictional_orders", display_name: "星舟订单", description: "", tags: [], property_count: 4, link_count: 2, document_instance_count: 0, mapping_state: "unmapped", mapping_label: "未绑定数据集" }] };
beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.catalog).mockResolvedValue(summary as never);
  vi.mocked(modelingApi.personal).mockResolvedValue(modelingSession({ id: "personal-1", workspace_id: "w", unpublished_change_count: 0 }));
});
afterEach(cleanup);
it("reads a fixed-version summary and navigates with the same version without a full baseline", async () => {
  renderWithProviders(<MemoryRouter><PublishedTypeCatalogPage initialKind="object_type" /></MemoryRouter>);
  const link = await screen.findByRole("link", { name: "星舟订单" });
  expect(link.getAttribute("href")).toContain("version=v7");
  expect(api.catalog).toHaveBeenCalledWith("w", expect.objectContaining({ version_id: "v7", kind: "object_type", limit: 20 }));
  expect(modelingApi.snapshot).not.toHaveBeenCalled();
  expect(api.presentation).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "下一页" }));
  await waitFor(() => expect(api.catalog).toHaveBeenLastCalledWith("w", expect.objectContaining({ version_id: "v7", cursor: "page-two" })));
});
it("resets the cursor when the search changes", async () => {
  renderWithProviders(<MemoryRouter><PublishedTypeCatalogPage initialKind="object_type" /></MemoryRouter>);
  await screen.findByRole("link", { name: "星舟订单" });
  fireEvent.change(screen.getByRole("searchbox", { name: "搜索目录" }), { target: { value: "星舟" } });
  await waitFor(() => expect(api.catalog).toHaveBeenLastCalledWith("w", expect.objectContaining({ q: "星舟", cursor: undefined, version_id: "v7" })));
});
it("shows personal unpublished count, links publish to the personal session, and updates on save events", async () => {
  vi.mocked(modelingApi.personal).mockResolvedValue(modelingSession({ id: "personal-1", workspace_id: "w", unpublished_change_count: 2 }));
  renderWithProviders(<MemoryRouter><PublishedTypeCatalogPage initialKind="object_type" /></MemoryRouter>);
  expect(await screen.findByText("2 项待发布")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "发布" })).toHaveAttribute("href", "/delivery?session=personal-1");

  act(() => notifyOntologySaved({
    workspaceId: "w",
    session: modelingSession({ id: "personal-1", workspace_id: "w", unpublished_change_count: 3 }),
  }));
  expect(await screen.findByText("3 项待发布")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "发布" })).toHaveAttribute("href", "/delivery?session=personal-1");
});
it("hides the unpublished count when the personal session has zero changes", async () => {
  renderWithProviders(<MemoryRouter><PublishedTypeCatalogPage initialKind="object_type" /></MemoryRouter>);
  await screen.findByRole("link", { name: "星舟订单" });
  await waitFor(() => expect(modelingApi.personal).toHaveBeenCalledWith("w"));
  expect(screen.queryByText(/项待发布/)).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "发布" })).toHaveAttribute("href", "/delivery");
});

it("opens the quick-view Drawer on row click with mapping, properties, 1-hop links and navigation actions", async () => {
  const draft = example("06-inheritance");
  const party = draft.object_types.find((o) => o.name === "party")!;
  vi.mocked(api.catalog).mockResolvedValue({
    ...summary,
    total: 1,
    next_cursor: null,
    items: [
      {
        id: party.id,
        kind: "object_type",
        name: party.name,
        display_name: party.display_name,
        description: party.description,
        tags: [],
        property_count: 5,
        link_count: 3,
        document_instance_count: 1,
        mapping_state: "mapped",
        mapping_label: "已映射",
      },
    ],
  } as never);
  vi.mocked(api.elementPresentation).mockResolvedValue({
    workspace_id: "w",
    version_id: "v7",
    representation: "element-1",
    complete: false,
    model: draft,
  } as never);

  renderWithProviders(<MemoryRouter><PublishedTypeCatalogPage initialKind="object_type" /></MemoryRouter>);
  const codeCell = await screen.findByText("party");
  expect(api.elementPresentation).not.toHaveBeenCalled();

  fireEvent.click(codeCell);
  const dialog = await screen.findByRole("dialog");
  expect(within(dialog).getByText("实体类型详情快览")).toBeInTheDocument();
  await waitFor(() => expect(api.elementPresentation).toHaveBeenCalledWith("w", "object_type", party.id, "v7"));
  expect(await within(dialog).findByText("数据映射")).toBeInTheDocument();
  expect(within(dialog).getByText("核心属性")).toBeInTheDocument();
  expect(within(dialog).getByText("直接关系（1 跳）")).toBeInTheDocument();
  expect(within(dialog).getByRole("button", { name: "就地编辑" })).toBeInTheDocument();
  expect(within(dialog).getByRole("button", { name: "打开完整详情" })).toBeInTheDocument();
});
