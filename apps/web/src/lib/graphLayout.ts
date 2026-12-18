/// <reference types="vite/client" />
import type { ELK, ElkNode, ElkPort } from "elkjs/lib/elk.bundled.js";
import type { GraphEdge } from "../api/types";
import tokens from "../styles/tokens.css?raw";

// ELK and React Flow need numbers before the first render. Read the same
// literal metrics as CSS, including in DOM-free layout tests.
const metrics = new Map(Array.from(tokens.matchAll(/--([\w-]+):\s*([\d.]+)(?:px|ms);/g),
  ([, name, value]) => [name, Number(value)] as const));
export function metric(name: string) {
  const value = metrics.get(name);
  if (value === undefined) throw new Error(`Missing numeric token --${name}`);
  return value;
}

export const NODE_WIDTH = metric("graph-card-width");
export const NODE_HEIGHT = metric("graph-card-height");
const ASPECT = 16 / 9;
export const LABEL_CHARS = 24;
const LABEL_HEIGHT = metric("graph-label-height");
const GAP = metric("graph-component-gap");
const RADIUS = metric("graph-edge-radius");

export type Point = { x: number; y: number };
type Box = Point & { width: number; height: number };
type LayoutEdge = Pick<GraphEdge, "id" | "source" | "target" | "kind"> &
  Partial<Pick<GraphEdge, "label" | "multiplicity">>;
export type Route = {
  from: Point;
  to: Point;
  points: Point[];
  label?: Point;
  loop: boolean;
};
type Layout = {
  positions: Map<string, Point>;
  routes: Map<string, Route>;
  components: Map<string, Box>;
  bounds: Box;
};

function compare(a: string, b: string) {
  return a < b ? -1 : a > b ? 1 : 0;
}

export function compactView(zoom: number, compact: boolean) {
  return zoom < (compact ? 0.58 : 0.52);
}

export function denseGraph(nodes: number, links: number) {
  return nodes > 30 || links > 40;
}

// Reserve the same monospace advance, padding and optional cardinality in
// ELK, the HTML chip and the camera. Full-width glyphs need a whole em.
export function labelWidth({ label, multiplicity }: Pick<LayoutEdge, "label" | "multiplicity">) {
  const advance = metric("graph-label-character");
  const text = Array.from(label ?? "").reduce((w, c) =>
    w + (c.charCodeAt(0) < 128 ? advance : metric("text-xs")), 0);
  return metric("space-lg") + Math.min(text, LABEL_CHARS * advance) +
    (multiplicity ? metric("space-xs") + 5 * advance : 0);
}

let engine: ELK | undefined;
async function getElk() {
  const { default: Elk } = await import("elkjs/lib/elk.bundled.js");
  return engine ??= new Elk({ algorithms: ["layered"] });
}

function connectedComponents(ids: string[], edges: LayoutEdge[]) {
  const neighbors = new Map(ids.map((id) => [id, new Set<string>()]));
  for (const { source, target } of edges) {
    neighbors.get(source)!.add(target);
    neighbors.get(target)!.add(source);
  }
  const parts: string[][] = [];
  for (const id of ids) {
    if (!neighbors.has(id)) continue;
    const part = new Set([id]);
    for (const node of part) {
      for (const next of neighbors.get(node)!) part.add(next);
      neighbors.delete(node);
    }
    parts.push([...part].sort());
  }
  return parts;
}

// Rank inheritance first. In dense graphs, respect inheritance depth across
// trees too, so cross-links don't stack entire trees one below the other.
function rankEdges(edges: LayoutEdge[], dense: boolean) {
  const children = new Map<string, string[]>();
  const parents = new Map(edges.filter((e) => e.kind === "extends").map((e) => [e.source, e.target]));
  function depth(id: string, seen = new Set<string>()): number {
    const parent = parents.get(id);
    return parent && !seen.has(id) ? 1 + depth(parent, seen.add(id)) : 0;
  }
  function reaches(id: string, goal: string, seen = new Set<string>()): boolean {
    if (seen.has(id)) return false;
    seen.add(id);
    return id === goal || !!children.get(id)?.some((next) => reaches(next, goal, seen));
  }
  return edges.map((edge) => {
    const { source, target, kind } = edge;
    const reverse = kind === "extends" || (source !== target &&
      (reaches(target, source) || (dense && depth(source) > depth(target))));
    const [a, b] = reverse ? [target, source] : [source, target];
    if (a !== b) children.set(a, [...(children.get(a) ?? []), b]);
    return { edge, a, b, reverse };
  });
}

async function layoutComponent(ids: string[], edges: LayoutEdge[]) {
  const key = JSON.stringify(ids);
  const positions = new Map<string, Point>();
  const routes = new Map<string, Route>();
  if (!edges.length) {
    positions.set(ids[0], { x: NODE_WIDTH / 2, y: NODE_HEIGHT / 2 });
    return { key, positions, routes, width: NODE_WIDTH, height: NODE_HEIGHT };
  }

  const dense = denseGraph(ids.length, edges.filter((e) => e.kind === "link_type").length);
  const ranked = rankEdges(edges, dense);
  const ports = new Map(ids.map((id) => [id, new Map<string, ElkPort>()]));
  const loopWidth = Math.max(0, ...edges.filter((e) => e.source === e.target).map(labelWidth));
  function port(id: string, side: string, name: string) {
    const group = ports.get(id)!;
    const key = JSON.stringify([id, side, name]);
    group.set(key, { id: key, width: 0, height: 0, layoutOptions: { "elk.port.side": side } });
    return key;
  }
  // Children use a single parent port. Independent relationship ports let
  // ELK order a fan around the center without tangling parallel links.
  const links = ranked.map(({ edge, a, b }, i) => {
    const loop = a === b;
    const inherits = edge.kind === "extends";
    return {
      id: String(i),
      sources: [port(a, loop ? "EAST" : "SOUTH", inherits ? "tree" : "out" + i)],
      targets: [port(b, loop ? "EAST" : "NORTH", "in" + i)],
      labels: inherits ? [] : [{
        text: edge.label ?? "", width: loop ? loopWidth : labelWidth(edge), height: LABEL_HEIGHT,
        layoutOptions: { "elk.edgeLabels.inline": "true" },
      }],
    };
  });
  const children = ids.map((id, i) => {
    const list = [...ports.get(id)!.values()];
    const side = (p: ElkPort) => p.layoutOptions!["elk.port.side"];
    const loops = list.filter((p) => side(p) === "EAST");
    // Nest loops on the right, with a straight section tall enough for a chip.
    if (loops.length) for (const p of list) {
      const siblings = list.filter((q) => side(q) === side(p));
      const index = siblings.indexOf(p);
      const inset = (NODE_HEIGHT - LABEL_HEIGHT) / 2 - RADIUS;
      const offset = inset * (1 - Math.floor(index / 2) * 2 / loops.length);
      p.x = side(p) === "EAST" ? NODE_WIDTH : Math.round(NODE_WIDTH * (index + 1) / (siblings.length + 1));
      p.y = side(p) === "EAST" ? (index % 2 ? NODE_HEIGHT - offset : offset) : side(p) === "NORTH" ? 0 : NODE_HEIGHT;
    }
    return {
      id: "n" + i, width: NODE_WIDTH, height: NODE_HEIGHT, ports: list,
      layoutOptions: { "elk.portConstraints": loops.length ? "FIXED_POS" : "FIXED_SIDE" },
    };
  });
  const elk = await getElk();
  const result: ElkNode = await elk.layout({
    id: "root", children, edges: links,
    layoutOptions: {
      "elk.algorithm": "layered", "elk.direction": "DOWN", "elk.edgeRouting": "ORTHOGONAL",
      "elk.padding": "[top=0,left=0,bottom=0,right=0]",
      "elk.layered.nodePlacement.strategy": "NETWORK_SIMPLEX",
      "elk.spacing.nodeNode": String(dense ? metric("space-xl") : metric("graph-node-gap")),
      "elk.spacing.nodeSelfLoop": String(loopWidth / 2 + metric("space-xl")),
      "elk.spacing.edgeNode": String(metric("space-sm")),
      "elk.spacing.edgeEdge": String(metric("space-xs")),
      "elk.layered.spacing.nodeNodeBetweenLayers": String(dense ? metric("graph-node-gap") : GAP),
      "elk.layered.spacing.edgeNodeBetweenLayers": String(dense ? metric("space-sm") : metric("space-lg")),
      "elk.layered.spacing.edgeEdgeBetweenLayers": String(dense ? metric("space-xs") : metric("space-sm")),
    },
  });
  for (const node of result.children!) {
    positions.set(ids[Number(node.id.slice(1))], { x: node.x! + NODE_WIDTH / 2, y: node.y! + NODE_HEIGHT / 2 });
  }
  for (const line of result.edges!) {
    const { edge, reverse } = ranked[Number(line.id)];
    // A flat binary edge has exactly one section. Restore semantic direction
    // before drawing so the arrow always points to the original target.
    const section = line.sections![0];
    const points = [section.startPoint, ...(section.bendPoints ?? []), section.endPoint];
    if (reverse) points.reverse();
    const from = positions.get(edge.source)!;
    const to = positions.get(edge.target)!;
    const chip = line.labels?.[0];
    const loop = edge.source === edge.target;
    const label = chip && (loop ? { x: points[1].x, y: from.y }
      : { x: chip.x! + chip.width! / 2, y: chip.y! + LABEL_HEIGHT / 2 });
    routes.set(edge.id, { from, to, points, label, loop });
  }
  placeLabels(edges, positions, routes, result.width!, result.height!);
  return { key, positions, routes, width: result.width!, height: result.height! };
}

function distance(a: Point, b: Point) {
  return Math.abs(a.x - b.x) + Math.abs(a.y - b.y);
}

// ELK reserves inline slots even for crossing, parallel and inverse links.
// Keep a slot if it falls on the preferred straight run (aligning adjacent
// chips), or when moving to a longer run would obscure another element.
function placeLabels(edges: LayoutEdge[], cards: Map<string, Point>, routes: Map<string, Route>,
  width: number, height: number) {
  const obstacles: (Box & { owner?: string })[] = [...cards.values()].map((p) =>
    ({ ...p, width: NODE_WIDTH, height: NODE_HEIGHT }));
  const chips = new Map<string, Box>();
  for (const edge of edges) {
    const { points, label } = routes.get(edge.id)!;
    if (label) chips.set(edge.id, { ...label, width: labelWidth(edge), height: LABEL_HEIGHT });
    for (const [i, b] of points.slice(1).entries()) {
      const a = points[i];
      obstacles.push({ owner: edge.id, x: (a.x + b.x) / 2, y: (a.y + b.y) / 2,
        width: Math.abs(a.x - b.x), height: Math.abs(a.y - b.y) });
    }
  }
  for (const [id, chip] of chips) {
    const route = routes.get(id)!;
    if (route.loop) continue;
    const segments = obstacles.filter((b) => b.owner === id);
    const total = segments.reduce((sum, s) => sum + s.width + s.height, 0);
    let traveled = 0;
    let best = -Infinity;
    for (const { x, y, width: w, height: h } of segments) {
      const length = w + h;
      const score = length - Math.abs(traveled + length / 2 - total / 2);
      traveled += length;
      if (score <= best || length < (w ? chip.width : chip.height) + 2 * RADIUS) continue;
      if (w ? chip.y === y && Math.abs(x - chip.x) <= (w - chip.width) / 2 - RADIUS
        : chip.x === x && Math.abs(y - chip.y) <= (h - chip.height) / 2 - RADIUS) {
        best = score;
        route.label = { x: chip.x, y: chip.y };
        continue;
      }
      const overlaps = (b: Box) => Math.abs(x - b.x) < (chip.width + b.width) / 2 + RADIUS &&
        Math.abs(y - b.y) < (chip.height + b.height) / 2 + RADIUS;
      if (Math.min(x, width - x) < chip.width / 2 || Math.min(y, height - y) < chip.height / 2 ||
        obstacles.some((b) => b.owner !== id && overlaps(b)) ||
        [...chips.values()].some((b) => b !== chip && overlaps(b))) continue;
      best = score;
      route.label = { x, y };
    }
    Object.assign(chip, route.label);
  }
}

// Place new boxes in the first free space on a shelf. Unchanged components
// can keep their exact coordinates across edits, including an early-id insert.
function freeSpace(width: number, height: number, limit: number, boxes: Box[]) {
  const rows = [0, ...boxes.map((b) => b.y + b.height + GAP)].sort((a, b) => a - b);
  const ordered = [...boxes].sort((a, b) => a.x - b.x);
  for (const y of rows) {
    let x = 0;
    for (const b of ordered) {
      if (y + height + GAP <= b.y || b.y + b.height + GAP <= y) continue;
      if (x + width + GAP <= b.x) break;
      x = b.x + b.width + GAP;
    }
    if (x + width <= limit) return { x, y, width, height };
  }
  throw new Error("No free row for component");
}

export async function layoutGraph(
  nodes: { id: string }[],
  input: LayoutEdge[],
  previous?: Layout,
): Promise<Layout> {
  const ids = new Set(nodes.map((n) => n.id).sort());
  const edges = input.filter((e) => ids.has(e.source) && ids.has(e.target))
    .sort((a, b) => compare(a.kind, b.kind) || compare(a.id, b.id));
  const parts = await Promise.all(connectedComponents([...ids], edges).map((part) =>
    layoutComponent(part, edges.filter((e) => part.includes(e.source)))));
  parts.sort((a, b) => b.positions.size - a.positions.size || compare(a.key, b.key));

  const components = new Map<string, Box>();
  const positions = new Map<string, Point>();
  const routes = new Map<string, Route>();
  const area = parts.reduce((sum, p) => sum + (p.width + GAP) * (p.height + GAP), 0);
  const limit = Math.max(...parts.map((p) => p.width), Math.sqrt(area * ASPECT), 2 * NODE_WIDTH + GAP);
  const reserved = new Map<string, Box>();
  for (const { key, width, height } of parts) {
    const old = previous?.components.get(key);
    if (old?.width === width && old.height === height) reserved.set(key, old);
  }
  for (const { key, width, height, positions: local, routes: lines } of parts) {
    const box = reserved.get(key) ?? freeSpace(width, height, limit, [...reserved.values()]);
    reserved.set(key, box);
    components.set(key, box);
    const shift = (p: Point) => ({ x: p.x + box.x, y: p.y + box.y });
    for (const [id, point] of local) positions.set(id, shift(point));
    for (const [id, { from, to, points, label, loop }] of lines) {
      routes.set(id, { from: shift(from), to: shift(to), points: points.map(shift), label: label && shift(label), loop });
    }
  }
  // Stable coordinates can leave the first row empty after removal.
  // Fit the occupied rectangle, excluding any vacated leading space.
  const boxes = [...components.values()];
  const x = boxes.length ? Math.min(...boxes.map((b) => b.x)) : 0;
  const y = boxes.length ? Math.min(...boxes.map((b) => b.y)) : 0;
  const width = Math.max(0, ...boxes.map((b) => b.x + b.width - x));
  const height = Math.max(0, ...boxes.map((b) => b.y + b.height - y));
  return { positions, routes, components, bounds: { x, y, width, height } };
}

export function edgeGeometry(route: Route, from = route.from, to = route.to) {
  let { points, label } = route;
  const dx = from.x - route.from.x;
  const dy = from.y - route.from.y;
  if (route.loop && (dx || dy)) {
    points = points.map(({ x, y }) => ({ x: x + dx, y: y + dy }));
    if (label) label = { x: label.x + dx, y: label.y + dy };
  } else if (!route.loop && (dx || dy || to.x !== route.to.x || to.y !== route.to.y)) {
    // Dragging invalidates the stored route. Keep the original port offsets
    // and connect the moving cards with a live orthogonal step.
    const vertical = Math.abs(from.y - to.y) >= NODE_HEIGHT + GAP;
    const axis = vertical ? "y" : "x";
    const sign = to[axis] >= from[axis] ? 1 : -1;
    const anchor = (p: Point, end: Point, original: Point, direction: number) => vertical
      ? { x: p.x + (end.x - original.x), y: p.y + direction * NODE_HEIGHT / 2 }
      : { x: p.x + direction * NODE_WIDTH / 2, y: p.y + (end.x - original.x) * NODE_HEIGHT / NODE_WIDTH };
    const a = anchor(from, points[0], route.from, sign);
    const b = anchor(to, points.at(-1)!, route.to, -sign);
    const mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
    points = [a, { ...a, [axis]: mid[axis] }, { ...b, [axis]: mid[axis] }, b];
    if (label) label = mid;
  }
  let path = `M ${points[0].x},${points[0].y}`;
  for (let i = 1; i < points.length - 1; i++) {
    const a = points[i - 1], p = points[i], b = points[i + 1];
    const r = Math.min(RADIUS, distance(a, p) / 2, distance(p, b) / 2);
    const sx = Math.sign(p.x - a.x), sy = Math.sign(p.y - a.y);
    const tx = Math.sign(b.x - p.x), ty = Math.sign(b.y - p.y);
    const turn = sx * ty - sy * tx;
    if (!turn) {
      path += ` L ${p.x},${p.y}`;
      continue;
    }
    path += ` L ${p.x - sx * r},${p.y - sy * r} A ${r} ${r} 0 0 ${turn > 0 ? 1 : 0} ${p.x + tx * r},${p.y + ty * r}`;
  }
  const last = points.at(-1)!;
  return { path: path + ` L ${last.x},${last.y}`, label };
}

// The built-in fitView measures nodes only. Use the packed extent including
// loop labels, and keep the drawing clear of the overlay controls.
export function graphViewport(bounds: Box, width: number, height: number, semantic: boolean) {
  const gap = metric("space-xl");
  const top = semantic ? gap * 2 : gap;
  const bottom = metric("graph-map-height") + gap * 1.5;
  const zoom = Math.max(0.01, Math.min(1,
    (width - 2 * gap) / bounds.width, (height - top - bottom) / bounds.height,
  ));
  return {
    zoom,
    x: width / 2 - (bounds.x + bounds.width / 2) * zoom,
    y: Math.min(height / 2, height - bottom - bounds.height * zoom / 2) -
      (bounds.y + bounds.height / 2) * zoom,
  };
}
