import { describe, expect, it } from "vitest";
import { example } from "../test/drafts";
import { countElementChanges, diffDatasetFields, diffLinkFields, diffMetricFields, diffObjectFields } from "./elementDiff";

describe("elementDiff", () => {
  it("detects modified object fields and aggregate changes", () => {
    const base = example("06-inheritance");
    const current = structuredClone(base);
    const person = current.object_types.find((o) => o.name === "person")!;
    expect(countElementChanges(base, current, "object_type", person.id)).toBe(0);

    person.description = "修改后的业务说明";
    person.tags = ["核心主数据"];
    const ownProp = current.properties.find((p) => p.owner_type_id === person.id)!;
    ownProp.display_name = "身份证号码";

    const fields = diffObjectFields(
      base.object_types.find((o) => o.id === person.id),
      person,
    );
    expect([...fields].sort()).toEqual(["description", "tags"]);
    expect(countElementChanges(base, current, "object_type", person.id)).toBe(3);
  });

  it("detects modified link, metric and dataset fields", () => {
    const base = example("01-basic-sales");
    const current = structuredClone(base);
    const link = current.link_types[0];
    link.multiplicity = "one_to_one";
    expect(diffLinkFields(base.link_types[0], link).has("multiplicity")).toBe(true);
    expect(countElementChanges(base, current, "link_type", link.id)).toBe(1);

    const dataset = current.datasets[0];
    dataset.description = "更新说明";
    expect(diffDatasetFields(base.datasets[0], dataset).has("description")).toBe(true);
    expect(countElementChanges(base, current, "dataset", dataset.id)).toBe(1);

    const metric = current.metrics[0];
    if (metric) {
      metric.display_name = "更新指标";
      expect(diffMetricFields(base.metrics[0], metric).has("display_name")).toBe(true);
      expect(countElementChanges(base, current, "metric", metric.id)).toBe(1);
    }
  });
});
