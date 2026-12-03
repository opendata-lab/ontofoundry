import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { example } from "../test/drafts";
import { renderWithProviders } from "../test/renderWithProviders";
import { modelingSession, sessionSummary } from "../test/apiRecords";
import { SessionPicker } from "./SessionPicker";

afterEach(cleanup);

const current = modelingSession(
  { id: "older", title: "电商核心业务本体构建", updated_at: "2026-09-22T07:00:00Z" },
  example("01-basic-sales"),
);

const sessions = [
  sessionSummary({
    id: "older",
    title: "电商核心业务本体构建",
    updated_at: "2026-09-22T07:00:00Z",
  }),
  sessionSummary({
    id: "newer",
    title: "供应链模型初始化",
    updated_at: "2026-09-22T08:00:00Z",
  }),
];

it("opens a searchable session table sorted by updated_at descending without status badges", () => {
  const onSelect = vi.fn();
  renderWithProviders(
    <SessionPicker session={current} sessionId="older" sessions={sessions} onSelect={onSelect} />,
  );

  const trigger = screen.getByRole("button", { name: "电商核心业务本体构建" });
  fireEvent.click(trigger);
  expect(trigger).toHaveAttribute("aria-expanded", "true");
  const dialog = screen.getByRole("dialog", { name: "选择建模会话" });
  expect(within(dialog).queryByRole("columnheader", { name: "状态" })).not.toBeInTheDocument();
  const rows = within(dialog).getAllByRole("row").filter((row) => row.getAttribute("data-row-key"));
  expect(rows).toHaveLength(2);
  expect(rows[0]).toHaveTextContent("供应链模型初始化");
  expect(rows[1]).toHaveTextContent("电商核心业务本体构建");
  expect(rows[1]).toHaveAttribute("aria-selected", "true");

  fireEvent.change(within(dialog).getByRole("searchbox", { name: "搜索建模会话" }), {
    target: { value: "供应链" },
  });
  expect(within(dialog).queryByText("电商核心业务本体构建")).not.toBeInTheDocument();
  fireEvent.click(within(dialog).getByText("供应链模型初始化"));

  expect(onSelect).toHaveBeenCalledWith("newer");
  expect(trigger).toHaveAttribute("aria-expanded", "false");
});

it("says when nothing matches and when the workspace has no sessions", () => {
  const view = renderWithProviders(
    <SessionPicker session={null} sessionId={null} sessions={sessions} onSelect={vi.fn()} />,
  );
  fireEvent.click(screen.getByRole("button", { name: "选择建模会话" }));
  const dialog = screen.getByRole("dialog", { name: "选择建模会话" });
  fireEvent.change(within(dialog).getByRole("searchbox", { name: "搜索建模会话" }), {
    target: { value: "不存在" },
  });
  expect(within(dialog).getByText("没有匹配的会话")).toBeInTheDocument();
  view.unmount();

  renderWithProviders(<SessionPicker session={null} sessionId={null} sessions={[]} onSelect={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "选择建模会话" }));
  expect(within(screen.getByRole("dialog", { name: "选择建模会话" })).getByText("暂无建模会话")).toBeInTheDocument();
});
