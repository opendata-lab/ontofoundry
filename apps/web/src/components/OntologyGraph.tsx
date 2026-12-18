import {
  Background, BackgroundVariant, BaseEdge, EdgeLabelRenderer, Handle,
  MiniMap, Position, ReactFlow, useInternalNode, useNodesState,
  type Edge, type EdgeProps, type Node, type NodeProps, type ReactFlowInstance,
} from "@xyflow/react";
import { Alert, Button, Empty } from "antd";
import { Box, Minus, Plus, Scan } from "lucide-react";
import { createContext, useCallback, useContext, useEffect, useId, useMemo, useRef, useState, type CSSProperties } from "react";
import { LoadingSurface } from "./AsyncState";
import type { GraphEdge, GraphNode, TypeGraph } from "../api/types";
import {
  NODE_HEIGHT, NODE_WIDTH, LABEL_CHARS, compactView, denseGraph, edgeGeometry, graphViewport, labelWidth, layoutGraph, metric,
  type Route,
} from "../lib/graphLayout";

export type SelectedGraphItem =
  | { category: "node"; item: GraphNode }
  | { category: "edge"; item: GraphEdge }
  | null;

type Emphasis = "normal" | "match" | "dimmed";
type OntologyFlowNode = Node<{
  item: GraphNode;
  emphasis: Emphasis;
  focused: boolean;
}, "ontology">;
type OntologyFlowEdge = Edge<{
  item: GraphEdge;
  dense: boolean;
  emphasis: Emphasis;
  route: Route;
}, "ontology">;
type Flow = ReactFlowInstance<OntologyFlowNode, OntologyFlowEdge>;

const multiplicities = { one_to_one: "1 — 1", many_to_one: "N — 1", many_to_many: "N — N" };
const markerSize = metric("graph-marker");
const mapSize = { width: metric("graph-map-width"), height: metric("graph-map-height") };
const iconSize = metric("space-md");
const duration = metric("dur-short");

// Label buttons live outside the SVG and need the same actions as the path.
const Canvas = createContext<{
  compact: boolean;
  selectEdge: (edge: GraphEdge) => void;
  openEdge: (edge: GraphEdge) => void;
} | null>(null);

function classes(...values: (string | false | undefined)[]) {
  return values.filter(Boolean).join(" ");
}

function OntologyNodeView({ data, selected }: NodeProps<OntologyFlowNode>) {
  const { item, emphasis, focused } = data;
  const { compact } = useContext(Canvas)!;
  return (
    <div
      className={classes(
        "flex items-center gap-3 rounded-md border bg-surface px-3 shadow-graph transition motion-reduce:transition-none",
        emphasis === "dimmed" && "opacity-20",
        focused || selected || emphasis === "match" ? "border-accent" : "border-rule",
        selected && "ring-4 ring-accent-soft",
      )}
      style={{ width: NODE_WIDTH, height: NODE_HEIGHT }}
      title={[item.label, item.name, item.description].filter(Boolean).join(" · ")}
    >
      <Handle className="opacity-0" type="target" position={Position.Top} />
      {compact ? (
        <strong className="graph-overview-name mx-auto truncate text-center text-base leading-tight font-semibold text-ink">
          {item.label}
        </strong>
      ) : <>
        <span className={classes(
          "grid size-8 shrink-0 place-items-center rounded-sm",
          selected || focused ? "bg-accent text-accent-ink" : "bg-object-soft text-object",
        )}>
          <Box size={metric("space-lg")} />
        </span>
        <span className="grid min-w-0 flex-1 gap-1">
          <strong className="truncate text-sm leading-tight font-semibold text-ink">{item.label}</strong>
          <span className="flex items-center gap-1 text-xs leading-tight text-muted">
            <span className="truncate font-mono">{item.name}</span>
            {item.attribute_count != null && (
              <span className="shrink-0">· {item.attribute_count} 个属性</span>
            )}
          </span>
        </span>
      </>}
      <Handle className="opacity-0" type="source" position={Position.Bottom} />
    </div>
  );
}

function OntologyEdgeView({ id, source, target, data, selected }: EdgeProps<OntologyFlowEdge>) {
  const from = useInternalNode(source)?.internals.positionAbsolute;
  const to = useInternalNode(target)?.internals.positionAbsolute;
  const { compact, selectEdge, openEdge } = useContext(Canvas)!;
  const marker = useId();
  if (!from || !to || !data) return null;
  const { item, emphasis, route } = data;
  const { path, label } = edgeGeometry(route,
    { x: from.x + NODE_WIDTH / 2, y: from.y + NODE_HEIGHT / 2 },
    { x: to.x + NODE_WIDTH / 2, y: to.y + NODE_HEIGHT / 2 },
  );
  const inherits = item.kind === "extends";
  const strong = emphasis === "match" || (selected && emphasis !== "dimmed");
  const quiet = data.dense && !inherits && !strong;
  const color = strong ? "var(--color-accent)" : inherits ? "var(--graph-inheritance)"
    : quiet ? "var(--graph-dense-link)" : "var(--color-graph-edge)";
  const strokeWidth = strong ? "var(--graph-active-stroke)" : quiet ? "var(--graph-dense-stroke)" : "var(--graph-stroke)";
  const cardinality = item.multiplicity && multiplicities[item.multiplicity];
  const name = Array.from(item.label);
  return (
    <>
      <defs>
        <marker id={marker} markerWidth={markerSize} markerHeight={markerSize}
          markerUnits="userSpaceOnUse" viewBox="0 0 12 12" orient="auto" refX="12" refY="6">
          <path d={inherits ? "M1 1 L10 6 L1 11 Z" : "M2 2 L10 6 L2 10 Z"}
            stroke={color} strokeWidth="var(--graph-stroke)" fill={inherits ? "var(--color-surface)" : color} />
        </marker>
      </defs>
      <BaseEdge
        id={id}
        path={path}
        markerEnd={`url(#${marker})`}
        style={{ stroke: color, strokeWidth: compact ? `calc(${strokeWidth} * var(--graph-scale))` : strokeWidth }}
        className={classes("transition-opacity motion-reduce:transition-none", emphasis === "dimmed" && "opacity-20")}
        interactionWidth={metric("space-lg")}
      />
      {label && (!compact || strong) && (
        <EdgeLabelRenderer>
          <Button
            size="small"
            className={classes(
              "nodrag nopan pointer-events-auto absolute w-max gap-2 rounded-xs bg-surface px-2 text-xs shadow-none",
              strong ? "z-10 border-accent text-accent" : "border-rule text-ink-2",
              emphasis === "dimmed" && "opacity-20",
            )}
            title={[item.label, cardinality, item.description].filter(Boolean).join(" · ")}
            style={{
              maxWidth: labelWidth(item), height: metric("graph-label-height"),
              fontSize: "var(--text-xs)",
              transform: `translate(-50%, -50%) translate(${label.x}px, ${label.y}px)`,
            }}
            onClick={(event) => {
              event.stopPropagation();
              selectEdge(item);
            }}
            onDoubleClick={(event) => {
              event.stopPropagation();
              openEdge(item);
            }}
          >
            <span className="min-w-0 truncate font-mono">
              {name.length > LABEL_CHARS ? name.slice(0, LABEL_CHARS - 1).join("") + "…" : item.label}
            </span>
            {cardinality && <span className="shrink-0 font-mono text-object">{cardinality}</span>}
          </Button>
        </EdgeLabelRenderer>
      )}
    </>
  );
}

const nodeTypes = { ontology: OntologyNodeView };
const edgeTypes = { ontology: OntologyEdgeView };

type Layout = Awaited<ReturnType<typeof layoutGraph>>;

function buildElements(graph: TypeGraph, layout: Layout) {
  const dense = denseGraph(graph.nodes.length, graph.edges.filter((e) => e.kind === "link_type").length);
  const nodes: OntologyFlowNode[] = graph.nodes.map((item) => {
    const point = layout.positions.get(item.id)!;
    return {
      id: item.id,
      type: "ontology", width: NODE_WIDTH, height: NODE_HEIGHT,
      position: { x: point.x - NODE_WIDTH / 2, y: point.y - NODE_HEIGHT / 2 },
      data: { item, emphasis: "normal", focused: false },
      ariaLabel: item.label,
    };
  });
  const edges: OntologyFlowEdge[] = graph.edges.filter((e) => layout.routes.has(e.id)).map((item) => ({
    id: item.id,
    ariaLabel: item.label,
    source: item.source,
    target: item.target,
    type: "ontology",
    data: { item, dense, emphasis: "normal", route: layout.routes.get(item.id)! },
  }));
  return { nodes, edges, layout };
}

function matches(item: GraphNode | GraphEdge, query: string) {
  return [item.label, item.name, item.description, ...(item.tags ?? [])]
    .join(" ").toLocaleLowerCase().includes(query);
}

// Include live positions after a drag, as well as any labels beyond the
// endpoint bounds (notably the loop beside a single selected card).
function viewBounds(flow: Flow, elements: ReturnType<typeof buildElements>, target?: string, relation?: string) {
  const nodes = flow.getNodes();
  const centers = new Map(nodes.map(({ id, position }) => [id, {
    x: position.x + NODE_WIDTH / 2, y: position.y + NODE_HEIGHT / 2,
  }]));
  const edges = target ? elements.edges.filter((e) => (e.data!.item.link_type_id ?? e.id) === relation)
    : elements.edges;
  const ids = target ? edges.length ? edges.flatMap((e) => [e.source, e.target]) : [target] : nodes.map((n) => n.id);
  if (!target && nodes.every(({ id }) => {
    const a = centers.get(id)!;
    const b = elements.layout.positions.get(id);
    return a.x === b?.x && a.y === b.y;
  })) return elements.layout.bounds;
  const bounds = flow.getNodesBounds(ids);
  for (const edge of edges) {
    const { label } = edgeGeometry(edge.data!.route, centers.get(edge.source), centers.get(edge.target));
    if (!label) continue;
    const halfWidth = labelWidth(edge.data!.item) / 2;
    const right = Math.max(bounds.x + bounds.width, label.x + halfWidth);
    const bottom = Math.max(bounds.y + bounds.height, label.y + metric("graph-label-height") / 2);
    bounds.x = Math.min(bounds.x, label.x - halfWidth);
    bounds.y = Math.min(bounds.y, label.y - metric("graph-label-height") / 2);
    bounds.width = right - bounds.x;
    bounds.height = bottom - bounds.y;
  }
  return bounds;
}

function Legend() {
  return (
    <div className="flex items-center gap-3 text-xs text-muted" aria-label="图例">
      <span className="flex items-center gap-1">
        <svg className="h-3 w-6" viewBox="0 0 24 12" aria-hidden="true">
          <path d="M0 6 H13 M13 1 L22 6 L13 11 Z" stroke="var(--graph-inheritance)"
            strokeWidth="var(--graph-stroke)" fill="var(--color-surface)" />
        </svg>
        继承
      </span>
      <span className="flex items-center gap-1">
        <svg className="h-3 w-6" viewBox="0 0 24 12" aria-hidden="true">
          <path d="M0 6 H14 M14 2 L22 6 L14 10 Z" stroke="var(--color-graph-edge)"
            strokeWidth="var(--graph-stroke)" fill="var(--color-graph-edge)" />
        </svg>
        关系
      </span>
    </div>
  );
}

type GraphProps = {
  graph: TypeGraph;
  query: string;
  onSelect: (item: SelectedGraphItem) => void;
  selection?: SelectedGraphItem;
  onOpen?: (item: SelectedGraphItem) => void;
  semantic?: boolean;
  viewportKey?: boolean;
};

type Elements = ReturnType<typeof buildElements>;

export function OntologyGraph({ graph, ...props }: GraphProps) {
  const surface = useRef<HTMLDivElement>(null);
  const previous = useRef<Layout | undefined>(undefined);
  const [result, setResult] = useState<{ graph: TypeGraph; elements?: Elements; width: number; height: number }>();

  useEffect(() => {
    if (!graph.nodes.length) return;
    let active = true;
    void layoutGraph(graph.nodes, graph.edges, previous.current).then((layout) => {
      if (!active || !surface.current) return;
      previous.current = layout;
      setResult({
        graph, elements: buildElements(graph, layout),
        width: surface.current.clientWidth, height: surface.current.clientHeight,
      });
    }).catch(() => {
      if (active) setResult({ graph, width: 0, height: 0 });
    });
    return () => { active = false; };
  }, [graph]);

  if (!graph.nodes.length) {
    return (
      <div className="grid h-full place-items-center bg-canvas">
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无对象类型" />
      </div>
    );
  }
  // Mount once with final coordinates, camera and detail level together.
  return (
    <div ref={surface} className="size-full bg-canvas">
      {result?.graph !== graph ? <LoadingSurface label="正在布局图谱…" />
        : !result.elements ? <Alert type="error" showIcon message="图谱布局失败，请刷新页面重试" />
        : <GraphCanvas {...props} elements={result.elements}
            initial={graphViewport(result.elements.layout.bounds, result.width, result.height, !!props.semantic)} />}
    </div>
  );
}

function GraphCanvas({
  elements, initial, query, onSelect, selection, onOpen, semantic = false, viewportKey,
}: Omit<GraphProps, "graph"> & { elements: Elements; initial: ReturnType<typeof graphViewport> }) {
  const [nodes, , onNodesChange] = useNodesState(elements.nodes);
  const [focus, setFocus] = useState<SelectedGraphItem>(null);
  const [hover, setHover] = useState<SelectedGraphItem>(null);
  const [zoom, setZoom] = useState(Math.round(initial.zoom * 100));
  const [compact, setCompact] = useState(compactView(initial.zoom, false));
  const [flow, setFlow] = useState<Flow>();
  const canvas = useRef<HTMLDivElement>(null);
  const chosen = selection === undefined ? focus : selection;
  const selectedId = chosen?.item.id;
  const relation = chosen?.category === "edge" ? chosen.item.link_type_id ?? selectedId : undefined;
  const fit = useCallback((target?: string, link?: string) => {
    const surface = canvas.current;
    if (!flow || !surface?.clientWidth || !surface.clientHeight || !elements.nodes.length) return;
    const bounds = viewBounds(flow, elements, target, link);
    const viewport = graphViewport(bounds, surface.clientWidth, surface.clientHeight, semantic);
    void flow.setViewport(viewport, {
      duration: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : duration,
    });
  }, [flow, elements, semantic]);

  // Keep hover and query changes out of the camera. A hidden results tab may
  // first acquire a size long after its nodes were laid out.
  const target = selection?.item.id;
  const targetRelation = target ? relation : undefined;
  useEffect(() => {
    if (!canvas.current || !flow) return;
    let frame = 0;
    const refit = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => fit(target, targetRelation));
    };
    const observer = new ResizeObserver(refit);
    observer.observe(canvas.current);
    refit();
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [fit, flow, target, targetRelation, viewportKey]);

  const normalized = query.trim().toLocaleLowerCase();
  const active = hover?.item.id ?? selectedId;
  const activeRelation = hover?.category === "edge" ? hover.item.link_type_id ?? active : hover ? undefined : relation;
  const { shownNodes, shownEdges } = useMemo(() => {
    const highlighted = new Set<string>();
    const visible = new Set<string>();
    if (active && !activeRelation) visible.add(active);
    for (const edge of elements.edges) {
      const item = edge.data!.item;
      const hit = activeRelation ? (item.link_type_id ?? edge.id) === activeRelation
        : active ? edge.source === active || edge.target === active
        : normalized && matches(item, normalized);
      if (hit) {
        highlighted.add(edge.id);
        visible.add(edge.source);
        visible.add(edge.target);
      }
    }
    const shownNodes: OntologyFlowNode[] = nodes.map((node) => {
      const hit = normalized && matches(node.data.item, normalized);
      const dim = (active || normalized) && !visible.has(node.id) && (active || !hit);
      return {
        ...node,
        selected: node.id === selectedId,
        data: { ...node.data, focused: node.id === active,
          emphasis: dim ? "dimmed" : hit || visible.has(node.id) ? "match" : "normal" },
      };
    });
    const shownEdges: OntologyFlowEdge[] = elements.edges.map((edge) => ({
      ...edge,
      selected: edge.id === selectedId,
      data: {
        ...edge.data!,
        emphasis: highlighted.has(edge.id) ? "match" : active || normalized ? "dimmed" : "normal",
      },
    }));
    return { shownNodes, shownEdges };
  }, [nodes, elements.edges, active, activeRelation, normalized, selectedId]);

  const controlled = selection !== undefined;
  const select = useCallback((item: SelectedGraphItem) => {
    if (!controlled) setFocus(item);
    onSelect(item);
  }, [controlled, onSelect]);
  const actions = useMemo(() => ({
    compact,
    selectEdge: (item: GraphEdge) => select({ category: "edge", item }),
    openEdge: (item: GraphEdge) => onOpen?.({ category: "edge", item }),
  }), [compact, select, onOpen]);
  return (
    <div className={classes("relative size-full", !flow && "opacity-0", compact && "graph-overview")}
      ref={canvas} style={{ "--graph-zoom": zoom / 100 } as CSSProperties}>
      <Canvas.Provider value={actions}>
        <ReactFlow
          nodes={shownNodes}
          onNodesChange={onNodesChange}
          edges={shownEdges}
          nodeTypes={nodeTypes}
          edgeTypes={edgeTypes}
          onInit={setFlow}
          defaultViewport={initial}
          minZoom={0.01}
          maxZoom={2}
          nodesConnectable={false}
          deleteKeyCode={null}
          proOptions={{ hideAttribution: true }}
          onPaneClick={() => select(null)}
          onNodeMouseEnter={(_, node) => setHover({ category: "node", item: node.data.item })}
          onNodeMouseLeave={() => setHover(null)}
          onEdgeMouseEnter={(_, edge) => setHover({ category: "edge", item: edge.data!.item })}
          onEdgeMouseLeave={() => setHover(null)}
          onNodeClick={(_, node) => select({ category: "node", item: node.data.item })}
          onNodeDoubleClick={(_, node) => onOpen?.({ category: "node", item: node.data.item })}
          onEdgeClick={(_, edge) => actions.selectEdge(edge.data!.item)}
          onEdgeDoubleClick={(_, edge) => actions.openEdge(edge.data!.item)}
          onMove={(_, viewport) => {
            setZoom(Math.round(viewport.zoom * 100));
            setCompact((previous) => compactView(viewport.zoom, previous));
          }}
          ariaLabelConfig={{ "minimap.ariaLabel": "缩略图，点击定位；方向键移动画布" }}
          aria-label="语义图谱"
          className="bg-canvas"
        >
          <Background variant={BackgroundVariant.Dots} gap={metric("space-lg")}
            size={metric("graph-dot-size")} color="var(--graph-dot)" />
          {(nodes.length > 1 || elements.edges.length > 0) && (
            <MiniMap
              position="bottom-right"
              pannable
              zoomable
              nodeBorderRadius={metric("radius-xs")}
              nodeColor={(n) => n.selected ? "var(--color-accent)" : "var(--color-rule-strong)"}
              maskColor="var(--color-shadow)"
              maskStrokeColor="var(--color-graph-edge)"
              className="m-4 overflow-hidden rounded-sm border border-rule bg-surface shadow-panel"
              style={mapSize}
            />
          )}
        </ReactFlow>
      </Canvas.Provider>
      <div className="absolute bottom-4 left-4 z-10 flex flex-col items-start gap-2">
        {!!elements.edges.length && <Legend />}
        <div role="group" aria-label="画布操作"
          className="flex items-center rounded-sm border border-rule bg-surface text-xs text-muted shadow-panel">
          <Button type="text" aria-label="缩小" title="缩小" disabled={zoom <= 1}
            icon={<Minus size={iconSize} />} onClick={() => void flow?.zoomOut()} />
          <span className="min-w-10 text-center tabular-nums">{zoom}%</span>
          <Button type="text" aria-label="放大" title="放大" disabled={zoom >= 200}
            icon={<Plus size={iconSize} />} onClick={() => void flow?.zoomIn()} />
          <span className="h-4 border-l border-rule" />
          <Button type="text" aria-label="适应画布" title="适应画布"
            icon={<Scan size={iconSize} />} onClick={() => fit()} />
        </div>
      </div>
    </div>
  );
}
