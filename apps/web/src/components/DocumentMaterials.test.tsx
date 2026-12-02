import { cleanup, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { modelingApi } from "../api/client";
import type { ManagedMaterial, Workspace } from "../api/types";
import { renderWithProviders } from "../test/renderWithProviders";
import { DocumentMaterials } from "./DocumentMaterials";

const usage = { object_types: 0, link_types: 0, properties: 0, rules: 0, metrics: 0, material_objects: 0, material_links: 0, references: [], can_delete: true };
const material = (patch: Partial<ManagedMaterial>): ManagedMaterial =>
  ({ id: "m", name: "虚构采购说明.md", byte_size: 120, chunk_count: 1, sha256: "a".repeat(64), usage, ...patch }) as ManagedMaterial;

beforeEach(() => {
  vi.spyOn(modelingApi, "materialOverview").mockResolvedValue({
    items: [
      material({ id: "doc", name: "虚构采购说明.md", origin: "upload" }),
      material({ id: "request", name: "建模需求-2026-10-25-1646.md", origin: "conversation_request" }),
      material({ id: "receipt", name: "表结构收据 · 虚构采购库 · 2026-10-21", origin: "table_receipt" }),
    ],
  });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe("document materials", () => {
  it("lists only uploaded documents and hides receipt and conversation request filters", async () => {
    renderWithProviders(<DocumentMaterials workspace={{ id: "w", role: "admin" } as Workspace} />);
    expect(await screen.findByText("虚构采购说明.md")).toBeInTheDocument();
    expect(screen.queryByText("建模需求-2026-10-25-1646.md")).toBeNull();
    expect(screen.queryByText("表结构收据 · 虚构采购库 · 2026-10-21")).toBeNull();
    expect(screen.queryByRole("combobox", { name: "文档来源" })).toBeNull();
    expect(screen.getByText("1 个文档")).toBeInTheDocument();
  });

  it.each([
    ["viewer member", { role: "viewer" as const, is_public: false, visibility: "member" as const }],
    ["public non-member", { role: null, is_public: true, visibility: "public" as const }],
  ])("hides upload, archive and delete actions for %s", async (_label, patch) => {
    renderWithProviders(<DocumentMaterials workspace={{ id: "w", ...patch } as Workspace} />);
    expect(await screen.findByText("虚构采购说明.md")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /上传文档/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /归档/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /删除/ })).toBeNull();
  });
});
