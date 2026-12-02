import {
  act,
  cleanup,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  createMemoryRouter,
  Link,
  RouterProvider,
  useParams,
  useRoutes,
  useSearchParams,
} from "react-router-dom";
import { useContext, useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PageTabContext, usePageTab } from "../hooks/usePageTab";
import { renderWithProviders } from "../test/renderWithProviders";
import { WorkspaceTabs } from "./WorkspaceTabs";

let latestReplaceHref: ((href: string) => void) | undefined;

function TestPage() {
  const { typeId } = useParams();
  const [params] = useSearchParams();
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const tab = useContext(PageTabContext);
  if (params.get("session") === "new") latestReplaceHref = tab?.replaceHref;
  usePageTab({
    title: typeId ? `对象 ${typeId}` : undefined,
    dirty: !!typeId && !!text,
    busy,
  });
  return (
    <div className="test-scroll">
      <p>
        {typeId ?? "列表"} / {params.get("session") ?? "published"}
      </p>
      <input
        aria-label="页面输入"
        value={text}
        onChange={(e) => setText(e.target.value)}
      />
      <button onClick={() => setBusy(!busy)}>切换忙碌</button>
      <Link to="../objects/b?session=s2">打开 B</Link>
    </div>
  );
}
vi.mock("./WorkspaceRoutes", () => ({
  WorkspaceRoutes: ({ href }: { href: string }) =>
    useRoutes(
      [
        { path: "objects/:typeId", element: <TestPage /> },
        { path: "*", element: <TestPage /> },
      ],
      href,
    ),
}));
function Shell() {
  const { workspaceId = "w" } = useParams();
  return (
    <>
      <Link to="/">离开空间</Link>
      <Link to="/workspaces/other/view">其他空间</Link>
      <WorkspaceTabs key={workspaceId} workspaceId={workspaceId} userId="u" />
    </>
  );
}
function show(path = "/workspaces/w/view") {
  const router = createMemoryRouter(
    [
      { path: "/", element: <div>空间目录</div> },
      { path: "/workspaces/:workspaceId/*", element: <Shell /> },
    ],
    { initialEntries: [path] },
  );
  renderWithProviders(<RouterProvider router={router} />);
  return router;
}
const tabs = () => within(screen.getByRole("tablist", { name: "已打开的页面" }));
const tabItems = () =>
  tabs()
    .getAllByRole("tab")
    .filter((el) => el.hasAttribute("aria-selected"));
const input = () =>
  within(screen.getByRole("tabpanel")).getByRole("textbox", {
    name: "页面输入",
  });

beforeEach(() => {
  sessionStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("页签交互", () => {
  it("保存输入和滚动位置，冻结各页面参数，兼容相对链接和浏览器后退", async () => {
    const router = show("/workspaces/w/objects/a?session=s1");
    const original = input();
    fireEvent.change(original, { target: { value: "尚未保存" } });
    const scroll = original.parentElement!;
    scroll.scrollTop = 123;
    fireEvent.click(screen.getByRole("link", { name: "打开 B" }));
    await waitFor(() =>
      expect(router.state.location.pathname).toBe("/workspaces/w/objects/b"),
    );
    expect(screen.getByRole("tabpanel")).toHaveTextContent("b / s2");
    expect(document.querySelector('[role="tabpanel"][aria-hidden="true"]')).toHaveTextContent(
      "a / s1",
    );
    fireEvent.change(input(), { target: { value: "B 的内容" } });
    const tabA = tabs().getByRole("tab", { name: "对象 a 未保存" });
    expect(tabA).toHaveAttribute("aria-selected", "false");
    fireEvent.click(tabA);
    expect(tabA).toHaveAttribute("aria-selected", "true");
    expect(tabA.getAttribute("aria-controls")).toMatch(/^workspace-panel-/);
    expect(screen.getByRole("tabpanel")).toHaveAttribute(
      "id",
      tabA.getAttribute("aria-controls"),
    );
    expect(document.getElementById(tabA.getAttribute("aria-controls")!)).toBe(
      screen.getByRole("tabpanel"),
    );
    expect(input()).toBe(original);
    expect(input()).toHaveValue("尚未保存");
    expect(scroll.scrollTop).toBe(123);
    expect(tabItems()).toHaveLength(2);
    await act(() => router.navigate(-1));
    expect(input()).toHaveValue("B 的内容");
    expect(tabItems()).toHaveLength(2);
  });
  it("未保存关闭可取消，确认后移除且回到其他页", async () => {
    const router = show();
    await act(() => router.navigate("/workspaces/w/objects/a"));
    fireEvent.change(input(), { target: { value: "草稿" } });
    fireEvent.click(tabs().getByRole("button", { name: "关闭 对象 a" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("未保存");
    fireEvent.click(screen.getByRole("button", { name: "返回页面" }));
    expect(input()).toHaveValue("草稿");
    fireEvent.click(tabs().getByRole("button", { name: "关闭 对象 a" }));
    fireEvent.click(screen.getByRole("button", { name: "放弃并关闭" }));
    await waitFor(() =>
      expect(router.state.location.pathname).toBe("/workspaces/w/view"),
    );
    expect(tabItems()).toHaveLength(1);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });
  it("离开空间和刷新均保护后台草稿，取消不会丢失，确认后可离开", async () => {
    const router = show("/workspaces/w/objects/a");
    fireEvent.change(input(), { target: { value: "草稿" } });
    await act(() => router.navigate("/workspaces/w/view"));
    const unload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    fireEvent.click(screen.getByRole("link", { name: "离开空间" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("离开空间");
    fireEvent.click(screen.getByRole("button", { name: "返回页面" }));
    expect(router.state.location.pathname).toBe("/workspaces/w/view");
    fireEvent.click(screen.getByRole("link", { name: "离开空间" }));
    fireEvent.click(screen.getByRole("button", { name: "放弃并离开" }));
    await screen.findByText("空间目录");
  });
  it("空间历史互不混用，返回后按需挂载，关闭最后一页回到本体视图", async () => {
    const router = show();
    await act(() => router.navigate("/workspaces/w/objects"));
    fireEvent.click(screen.getByRole("link", { name: "其他空间" }));
    expect(tabItems()).toHaveLength(1);
    await act(() => router.navigate("/workspaces/w/view"));
    expect(tabItems()).toHaveLength(2);
    expect(document.querySelectorAll('[role="tabpanel"]')).toHaveLength(1);
    fireEvent.click(tabs().getByRole("button", { name: "关闭 本体对象" }));
    fireEvent.click(tabs().getByRole("button", { name: "关闭 本体视图" }));
    expect(tabItems()).toHaveLength(1);
    expect(router.state.location.pathname).toBe("/workspaces/w/view");
  });
  it("恢复的页签首次切换时，aria-controls 唯一指向可见页面", async () => {
    sessionStorage.setItem(
      "ontofoundry:page-tabs:u:w",
      JSON.stringify([
        { href: "/workspaces/w/view", title: "本体视图" },
        { href: "/workspaces/w/mappings", title: "数据映射" },
      ]),
    );
    show();
    expect(tabItems()).toHaveLength(2);
    fireEvent.click(tabs().getByRole("tab", { name: "数据映射" }));
    const tab = tabs().getByRole("tab", { name: "数据映射" });
    await waitFor(() => expect(tab).toHaveAttribute("aria-selected", "true"));
    const id = tab.getAttribute("aria-controls")!;
    expect(document.querySelectorAll(`[id="${id}"]`)).toHaveLength(1);
    expect(document.getElementById(id)).toBe(screen.getByRole("tabpanel"));
    expect(screen.getByRole("tabpanel")).toHaveTextContent("列表 / published");
    expect(document.querySelectorAll('[role="tabpanel"]')).toHaveLength(2);
  });
  it("后台页签忙碌时仍可切换和发布，但不可关闭该页签或离开空间", async () => {
    const router = show();
    fireEvent.click(screen.getByRole("button", { name: "切换忙碌" }));
    await act(() => router.navigate("/workspaces/w/delivery"));
    expect(router.state.location.pathname).toBe("/workspaces/w/delivery");
    expect(document.querySelector('[role="tabpanel"][aria-hidden="true"]')).toHaveTextContent("列表");
    fireEvent.click(tabs().getByRole("button", { name: "关闭 本体视图" }));
    expect(screen.getByRole("status")).toHaveTextContent("本体视图」的操作正在进行");
    const closeAlertBtn = screen.getByRole("button", { name: "关闭提示" });
    expect(closeAlertBtn).toBeInTheDocument();
    fireEvent.click(closeAlertBtn);
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
    fireEvent.click(tabs().getByRole("button", { name: "关闭 本体发布" }));
    expect(router.state.location.pathname).toBe("/workspaces/w/view");
    fireEvent.click(screen.getByRole("link", { name: "离开空间" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("操作正在进行");
    expect(screen.queryByRole("button", { name: "放弃并离开" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "返回页面" }));
    expect(router.state.location.pathname).toBe("/workspaces/w/view");
  });
  it("后台页签通过 replaceHref 升级地址时不抢占当前活动页签也不多开页签", async () => {
    latestReplaceHref = undefined;
    const router = show("/workspaces/w/builder?session=new");
    expect(tabItems()).toHaveLength(1);
    expect(latestReplaceHref).toBeTypeOf("function");
    await act(() => router.navigate("/workspaces/w/mappings"));
    expect(tabItems()).toHaveLength(2);
    expect(router.state.location.pathname).toBe("/workspaces/w/mappings");

    act(() => latestReplaceHref!("/workspaces/w/builder?session=s-created"));
    expect(tabItems()).toHaveLength(2);
    expect(router.state.location.pathname).toBe("/workspaces/w/mappings");

    fireEvent.click(tabs().getByRole("tab", { name: "本体构建" }));
    await waitFor(() =>
      expect(router.state.location.pathname + router.state.location.search).toBe(
        "/workspaces/w/builder?session=s-created",
      ),
    );
    expect(tabItems()).toHaveLength(2);
    expect(screen.getByRole("tabpanel")).toHaveTextContent("列表 / s-created");
  });
});
