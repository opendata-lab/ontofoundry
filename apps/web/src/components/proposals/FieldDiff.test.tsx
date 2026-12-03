import { cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { buildQualifiedReferenceNames } from "../../lib/actionFormat";
import { renderWithProviders } from "../../test/renderWithProviders";
import { FieldDiff } from "./FieldDiff";

afterEach(cleanup);

describe("FieldDiff", () => {
  it("renders action parameters and effects with resolved names", () => {
    const names = new Map([
      ["vt-1", "班组编码"],
      ["prop-1", "状态"],
      ["link-1", "受理班组关系"],
    ]);
    renderWithProviders(
      <FieldDiff
        names={names}
        changes={[
          {
            path: "parameters",
            before: [],
            after: [{ name: "team_code", display_name: "班组代码", value_kind: "string", value_type_id: "vt-1", required: true, description: "受理班组" }],
          },
          {
            path: "effects",
            before: [],
            after: [
              { kind: "set_property", property_id: "prop-1", description: "置为已派单" },
              { kind: "add_link", link_type_id: "link-1", description: "关联班组" },
            ],
          },
        ]}
      />,
    );

    expect(screen.getByText(/班组代码 \(team_code\)：文本 \/ 值类型「/)).toBeInTheDocument();
    expect(screen.getByText("班组编码")).toBeInTheDocument();
    expect(screen.getByText("状态")).toBeInTheDocument();
    expect(screen.getByText("受理班组关系")).toBeInTheDocument();
  });

  it("distinguishes rebinding between same-named properties using qualified names and preserves UUID hints", async () => {
    const names = buildQualifiedReferenceNames(
      [
        {
          object_types: [
            { id: "obj-wo", name: "work_order", display_name: "工单" },
            { id: "obj-team", name: "maintenance_team", display_name: "受理班组" },
          ],
          properties: [
            { id: "prop-wo-status", owner_type_id: "obj-wo", name: "status", display_name: "状态" },
            { id: "prop-team-status", owner_type_id: "obj-team", name: "status", display_name: "状态" },
          ],
          link_types: [
            { id: "link-handled", name: "handled_by", display_name: "受理班组关系", source_type_id: "obj-wo", target_type_id: "obj-team" },
          ],
        },
      ],
      new Map(),
    );
    renderWithProviders(
      <FieldDiff
        beforeNames={names}
        names={names}
        changes={[
          {
            path: "effects",
            before: [{ kind: "set_property", property_id: "prop-wo-status", description: "更新状态" }],
            after: [
              { kind: "set_property", property_id: "prop-team-status", description: "更新状态" },
              { kind: "add_link", link_type_id: "link-handled", description: "建立关联" },
            ],
          },
        ]}
      />,
    );

    expect(screen.getByText("工单.状态")).toBeInTheDocument();
    expect(screen.getByText("受理班组.状态")).toBeInTheDocument();
    expect(screen.getByText("受理班组关系（工单 → 受理班组）")).toBeInTheDocument();
    fireEvent.mouseOver(screen.getByText("受理班组.状态"));
    expect(await screen.findByText("prop-team-status")).toBeInTheDocument();
  });
});
