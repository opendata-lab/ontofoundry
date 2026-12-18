import { describe, expect, it } from "vitest";
import {
  NODE_HEIGHT, NODE_WIDTH, compactView, edgeGeometry, graphViewport, labelWidth, layoutGraph, metric,
  type Point,
} from "./graphLayout";

const nodes = (...ids: string[]) => ids.map((id) => ({ id }));
const link = (id: string, source: string, target: string) =>
  ({ id, source, target, label: "belongs_to", kind: "link_type" as const });
const child = (source: string, target: string) =>
  ({ id: `extends:${source}`, source, target, kind: "extends" as const });

const family = nodes("party", "person", "company", "supplier");
const relations = [
  child("person", "party"), child("company", "party"), child("supplier", "company"),
  link("back", "supplier", "party"), link("other", "party", "supplier"),
];

function onStraight(points: Point[], label: Point) {
  return points.slice(1).some((b, i) => {
    const a = points[i];
    return (a.x === label.x && b.x === label.x && (a.y - label.y) * (b.y - label.y) < 0) ||
      (a.y === label.y && b.y === label.y && (a.x - label.x) * (b.x - label.x) < 0);
  });
}

function clearsCards(points: Point[], cards: Point[]) {
  return points.slice(1).every((b, i) => {
    const a = points[i];
    return (a.x === b.x || a.y === b.y) && cards.every(({ x, y }) =>
      Math.max(a.x, b.x) <= x - NODE_WIDTH / 2 || Math.min(a.x, b.x) >= x + NODE_WIDTH / 2 ||
      Math.max(a.y, b.y) <= y - NODE_HEIGHT / 2 || Math.min(a.y, b.y) >= y + NODE_HEIGHT / 2);
  });
}

describe("分层画布", () => {
  it("keeps parents above aligned siblings even with a link cycle and routes past intervening cards", async () => {
    const { positions, routes } = await layoutGraph(family, relations);
    const y = (id: string) => positions.get(id)!.y;
    expect(y("party")).toBeLessThan(y("person"));
    expect(y("company")).toEqual(y("person"));
    expect(y("supplier")).toBeGreaterThan(y("company"));
    const trunk = routes.get("extends:person")!.points.at(-1);
    expect(trunk).toEqual(routes.get("extends:company")!.points.at(-1));
    expect(trunk!.y).toBe(y("party") + NODE_HEIGHT / 2);
    for (const e of relations) {
      const { points, from, to } = routes.get(e.id)!;
      expect(from).toEqual(positions.get(e.source));
      expect(to).toEqual(positions.get(e.target));
      expect(clearsCards(points, [...positions.values()])).toBe(true);
    }
  });

  it("reproduces the same positions, labels and paths after input reordering", async () => {
    const all = [...family, ...nodes("city", "region", "warehouse")];
    const edges = [...relations, link("in", "city", "region")];
    expect(await layoutGraph(all, edges)).toEqual(await layoutGraph([...all].reverse(), [...edges].reverse()));
  });

  it("packs 50 types side by side without overlap and fits a narrow initial viewport", async () => {
    const all = Array.from({ length: 50 }, (_, i) => ({ id: `type-${i}` }));
    const edges = all.flatMap(({ id }, i) => i % 10
      ? [link(`link-${i}`, all[i - 1].id, id)] : [link(`loop-${i}`, id, id)]);
    const { components, bounds, positions, routes } = await layoutGraph(all, edges);
    expect(positions.size).toBe(50);
    expect(components.size).toBe(5);
    expect(new Set([...components.values()].map((b) => b.x)).size).toBeGreaterThan(1);
    const points = [...positions.values()];
    for (const [i, a] of points.entries()) {
      for (const b of points.slice(i + 1)) {
        expect(Math.abs(a.x - b.x) >= NODE_WIDTH || Math.abs(a.y - b.y) >= NODE_HEIGHT).toBe(true);
      }
    }
    const { zoom, x, y } = graphViewport(bounds, 340, 420, false);
    expect(zoom).toBeGreaterThan(0);
    expect(x).toBeGreaterThan(0);
    expect(y).toBeGreaterThan(0);
    expect(x + bounds.width * zoom).toBeLessThan(340);
    expect(y + bounds.height * zoom).toBeLessThan(420);
    for (const { label } of routes.values()) {
      expect(label!.x + labelWidth(edges[0]) / 2).toBeLessThanOrEqual(bounds.width);
    }
  });

  it("packs 100 types with eight trees, cross links and isolates without cutting through cards", async () => {
    const all = Array.from({ length: 100 }, (_, i) => ({ id: `n${String(i).padStart(3, "0")}` }));
    const trees = Array.from({ length: 8 }, (_, t) => [0, 0, 0, 0, 1, 2].map((parent, i) =>
      child(all[t * 7 + i + 1].id, all[t * 7 + parent].id))).flat();
    let seed = 7;
    const next = () => all[(seed = (seed * 1103515245 + 12345) % 2147483648) % 90].id;
    const links = Array.from({ length: 70 }, (_, i) => ({
      ...link(`l${i}`, next(), next()),
      label: ["belongs_to", "places", "ships_from", "owned_by", "assigned_to"][i % 5],
      multiplicity: "many_to_one" as const,
    })).filter((e) => e.source !== e.target);
    const { bounds, positions, components, routes } = await layoutGraph(all, [...trees, ...links]);
    expect(bounds.width / bounds.height).toBeGreaterThanOrEqual(1);
    expect(bounds.width / bounds.height).toBeLessThanOrEqual(3);
    expect(graphViewport(bounds, 1200, 684, true).zoom).toBeGreaterThan(0.2);
    const boxes = [...components.values()];
    expect(new Set(boxes.slice(1).map((box) => box.y)).size).toBeGreaterThan(1);
    const cards = [...positions.values()];
    expect(cards).toHaveLength(100);
    for (const [i, a] of cards.entries()) {
      expect(cards.slice(i + 1).every((b) =>
        Math.abs(a.x - b.x) >= NODE_WIDTH || Math.abs(a.y - b.y) >= NODE_HEIGHT)).toBe(true);
    }
    expect(routes.size).toBe(trees.length + links.length);
    const chips: { center: Point; width: number }[] = [];
    for (const [id, route] of routes) {
      expect(clearsCards(route.points, cards), id).toBe(true);
      const { label } = route;
      if (!label) {
        expect(id.startsWith("extends:")).toBe(true);
        continue;
      }
      const w = labelWidth(links.find((link) => link.id === id)!);
      expect(onStraight(route.points, label), id).toBe(true);
      expect(chips.every(({ center, width }) => Math.abs(center.x - label.x) >= (width + w) / 2 ||
        Math.abs(center.y - label.y) >= metric("graph-label-height")), id).toBe(true);
      chips.push({ center: label, width: w });
      expect(cards.every((p) => Math.abs(p.x - label.x) >= (NODE_WIDTH + w) / 2 ||
        Math.abs(p.y - label.y) >= (NODE_HEIGHT + metric("graph-label-height")) / 2), id).toBe(true);
    }
  });

  it("orders components largest first and breaks ties by id across edits", async () => {
    const all = nodes("z", "y", "x", "b", "a", "d", "c", "e");
    const edges = [child("z", "y"), child("y", "x"), link("a", "a", "b"), link("c", "c", "d")];
    const before = await layoutGraph(all, edges);
    const after = await layoutGraph([...all.reverse(), ...nodes("f")], edges.reverse(), before);
    expect([...before.positions.keys()]).toEqual(["x", "y", "z", "a", "b", "c", "d", "e"]);
    expect([...after.components.keys()].slice(0, -1)).toEqual([...before.components.keys()]);
    for (const [id, p] of before.positions) expect(after.positions.get(id)).toEqual(p);
  });

  it("reserves up to 24 monospace characters plus separate space for cardinality", () => {
    const width = (label: string) => labelWidth({ label, multiplicity: "many_to_one" });
    const full = "a".repeat(24);
    expect(width("responsible_party")).toBeGreaterThan(width("responsible_"));
    expect(width(full) - width("")).toBe(24 * metric("graph-label-character"));
    expect(width(full)).toBeGreaterThan(labelWidth({ label: full }));
    expect(width(full + "_extra")).toBe(width(full));
  });

  it("holds the current detail level near the zoom threshold", () => {
    expect([0.51, 0.55, 0.57, 0.58, 0.54, 0.52, 0.51].reduce<boolean[]>((states, zoom) =>
      [...states, compactView(zoom, states.at(-1) ?? false)], [])).toEqual([true, true, true, false, false, false, true]);
  });

  it("centers a small graph when the overlay controls leave enough room", async () => {
    const { bounds } = await layoutGraph(family, relations);
    const { y, zoom } = graphViewport(bounds, 1200, 684, true);
    expect(y + bounds.height * zoom / 2).toBeCloseTo(342);
    const before = await layoutGraph([...family, ...nodes("town")], relations);
    const last = await layoutGraph(nodes("town"), [], before);
    expect(last.positions.get("town")).toEqual(before.positions.get("town"));
    const fit = graphViewport(last.bounds, 1200, 684, true);
    expect(fit.y + last.positions.get("town")!.y * fit.zoom).toBeCloseTo(342);
  });

  it("keeps unaffected components fixed when a sibling is added or removed", async () => {
    const all = [...family, ...nodes("warehouse", "zone", "town")];
    const edges = [...relations, link("in", "warehouse", "zone")];
    const before = await layoutGraph(all, edges);
    const after = await layoutGraph([...all, ...nodes("agency")], [...edges, child("agency", "party")], before);
    const restored = await layoutGraph(all, edges, after);
    for (const id of ["warehouse", "zone", "town"]) {
      expect(after.positions.get(id)).toEqual(before.positions.get(id));
      expect(restored.positions.get(id)).toEqual(before.positions.get(id));
    }
  });

  it("separates parallel and inverse labels, repeats loops and follows dragged endpoints", async () => {
    const { routes } = await layoutGraph(nodes("a", "b"), [
      link("one", "a", "b"), link("two", "a", "b"), link("back", "b", "a"),
      link("loop", "a", "a"), link("again", "a", "a"),
    ]);
    for (const { points, from, to, label } of routes.values()) {
      expect(onStraight(points, label!)).toBe(true);
      expect(clearsCards(points, [from, to])).toBe(true);
    }
    for (const group of [["one", "two", "back"], ["loop", "again"]]) {
      const xs = group.map((id) => routes.get(id)!.label!.x).sort((a, b) => a - b);
      for (let i = 1; i < xs.length; i++) expect(xs[i] - xs[i - 1]).toBeGreaterThan(labelWidth({ label: "belongs_to" }));
    }
    const loop = routes.get("loop")!;
    expect(edgeGeometry(loop, { ...loop.from, x: loop.from.x + 15 }).label!.x).toBe(loop.label!.x + 15);
    const edge = routes.get("one")!;
    expect(edgeGeometry(edge, edge.to, edge.to).path).not.toContain("NaN");
  });

  it("rounds only the bends and limits the radius on short segments", () => {
    const from = { x: 0, y: 0 }, to = { x: 40, y: 40 };
    const points = [from, { x: 0, y: 6 }, { x: 40, y: 6 }, to];
    const { path } = edgeGeometry({ points, from, to, loop: false });
    expect(path).toContain("L 0,3 A 3 3 0 0 0 3,6");
    expect(path).toContain("L 32,6 A 8 8 0 0 1 40,14");
    expect(path).not.toMatch(/[CQS]/);
  });

  it("handles empty, isolated and dangling data", async () => {
    expect((await layoutGraph([], [])).positions.size).toBe(0);
    const { positions, routes } = await layoutGraph(nodes("a"), [link("dangling", "a", "b")]);
    expect(positions.get("a")).toEqual({ x: NODE_WIDTH / 2, y: NODE_HEIGHT / 2 });
    expect(routes.size).toBe(0);
  });
});
