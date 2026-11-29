"use client";

/**
 * A diagram's canvas (6.6), in the view asked for. A flow (its checked spec) is drawn in one of
 * three views:
 * - **flowchart**: its steps top to bottom, numbered in reading order, where it starts and ends;
 * - **sequence**: who takes part as columns with lifelines, the messages numbered down the page
 *   (sequence-view.tsx);
 * - **architecture**: a system diagram, as drawn on a whiteboard: who uses it at the top, then
 *   its frontend, API, services and data, the databases and services outside it at the bottom,
 *   each part a box with its icon (a store a cylinder), the lines square (system-node.tsx);
 * and an ER diagram (a schema's) as its tables' cards, each relation from its key's row to the
 * column it names, its ends crow's feet (table-node.tsx).
 * Flowcharts and ER diagrams are laid out by ELK (off the main thread), the architecture by its
 * rows; edges solid where the graph proves them and dashed amber where they are inferred. A
 * floating toolbar fits the view, zooms, turns a flowchart, and exports (SVG, PNG, Mermaid); a
 * minimap shows where the view is. A click on a node picks it (it opens beside the canvas).
 */
import "@xyflow/react/dist/style.css";

import {
  Background,
  BackgroundVariant,
  MarkerType,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type Edge,
  type Node,
  type EdgeTypes,
  type NodeTypes,
} from "@xyflow/react";
import type { ElkNode } from "elkjs/lib/elk-api";
import { ArrowDown, ArrowRight, Download, Maximize, Minus, Network, Plus } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  flowEnds,
  stepOrder,
  type DiagramKind,
  type Spec,
  type SpecEdge,
  type SpecNode,
} from "@/lib/api/diagrams";
import {
  elkGraph,
  layout,
  positionsOf,
  type FlowDirection,
  type Placed,
} from "@/lib/diagrams/elk-layout";
import { erGraph, relationEnds } from "@/lib/diagrams/er-layout";
import { focusOf } from "@/lib/diagrams/focus";
import { placedSystem, systemGraph } from "@/lib/diagrams/system-layout";

import { BlueprintNode, laneOf, type BlueprintData } from "./blueprint-node";
import {
  PartNode,
  RowLabelNode,
  SystemNode,
  TableNode,
  type PartData,
  type RowLabelData,
  type SystemData,
  type TableData,
} from "./diagram-nodes";
import { RelationMarkers, relationMarkers } from "./er-markers";
import { RouteEdge } from "./route-edge";
import { SequenceView } from "./sequence-view";
import { colorOf } from "./system-color";

const EDGE_TYPES: EdgeTypes = { route: RouteEdge };
const NODE_TYPES: NodeTypes = {
  blueprint: BlueprintNode,
  system: SystemNode,
  part: PartNode,
  row: RowLabelNode,
  table: TableNode,
};
// The exports are loaded when one is asked for: no page pays for them until then.
const exporting = () => import("@/lib/diagrams/export");
const VERIFIED = "var(--text-muted)";
const INFERRED = "var(--warn)";
const ROW_LABEL_WIDTH = 120;
const ROW_LABEL_GAP = 48;
const MINIMAP_FROM = 12; // nodes

/** A line's stroke: solid where the graph proves it, dashed amber where inferred; a request
 * (the frontend calling the API) the strongest, a dependency the faintest. */
export function edgeStyle(edge: SpecEdge) {
  const width = edge.relation === "requests" ? 2.25 : edge.relation === "depends" ? 1 : 1.5;
  return edge.verified
    ? { stroke: VERIFIED, strokeWidth: width }
    : { stroke: INFERRED, strokeWidth: width, strokeDasharray: "6 4" };
}

/** A graph laid out by ELK: each node's place (none until it is done). ``key`` says when the
 * input changed. */
function useLaid(key: string, graph: () => ElkNode, on: boolean): ElkNode | null {
  return useLaidFor(key, graph, on, null)?.laid ?? null;
}

/** The layout with what it was made from (``input``): until ELK is done with a new input, the
 * last one's, drawn as it was laid out (an open part's lines on their own routes, never on
 * another layout's). */
function useLaidFor<T>(
  key: string,
  graph: () => ElkNode,
  on: boolean,
  input: T,
): { laid: ElkNode; input: T } | null {
  const [laid, setLaid] = useState<{ laid: ElkNode; input: T } | null>(null);
  useEffect(() => {
    if (!on) return;
    let live = true;
    void layout(graph()).then(
      (done) => {
        if (live) setLaid({ laid: done, input });
      },
      () => {
        if (live) setLaid({ laid: { id: "root", children: [] }, input });
      },
    );
    return () => {
      live = false;
    };
    // The key says when the layout's input changed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, on]);
  return laid;
}

function useElk(key: string, graph: () => ElkNode, on: boolean): Record<string, Placed> | null {
  const laid = useLaid(key, graph, on);
  return useMemo(() => (laid ? positionsOf(laid) : null), [laid]);
}

const DIM = 0.18;

interface CanvasProps {
  spec: Spec;
  edges: readonly SpecEdge[];
  mermaid: string;
  title: string;
  selected: string | null;
  onSelect: (node: SpecNode | null) => void;
  added?: ReadonlySet<string> | undefined;
  /** A line picked (by its index in ``edges``): it and its ends light up, the rest dims. */
  selectedEdge?: number | null;
  onSelectEdge?: ((index: number | null) => void) | undefined;
  /** Which view (the diagram's own kind unless said). */
  view?: DiagramKind | undefined;
  /** Which way a flowchart is laid out first (top to bottom unless said). */
  initialDirection?: FlowDirection;
  /** An architecture's parts that open (into how many modules), and opening or closing one. */
  openable?: ReadonlyMap<string, number> | undefined;
  onToggle?: ((id: string) => void) | undefined;
  /** Every dependency drawn (imports, references), or only the whiteboard's lines. */
  every?: boolean | undefined;
  onEvery?: ((every: boolean) => void) | undefined;
}

export function DiagramCanvas(props: CanvasProps) {
  const view = props.view ?? props.spec.kind;
  if (view === "sequence") return <Sequence {...props} />;
  return (
    <ReactFlowProvider>
      <Canvas {...props} view={view} />
    </ReactFlowProvider>
  );
}

function Sequence({ spec, edges, mermaid, title, selected, onSelect, added }: CanvasProps) {
  return (
    <div className="relative h-full min-h-[28rem] w-full" data-testid="diagram-canvas">
      <SequenceView
        spec={spec}
        edges={edges}
        selected={selected}
        onSelect={onSelect}
        added={added}
      />
      <div
        className="absolute top-3 right-3 flex items-center gap-0.5 rounded-lg border border-line bg-surface-1/80 p-1 shadow-sm backdrop-blur"
        role="toolbar"
        aria-label="Diagram tools"
      >
        <ExportMenu
          svg={() =>
            void exporting().then(({ download, exportSequenceSvg }) => {
              download(`${title}.svg`, exportSequenceSvg(spec, edges), "image/svg+xml");
            })
          }
          png={() =>
            void exporting().then(async ({ download, exportSequenceSvg, svgToPng }) => {
              download(`${title}.png`, await svgToPng(exportSequenceSvg(spec, edges)));
            })
          }
          mermaid={() =>
            void exporting().then(({ download }) => {
              download(`${title}.mmd`, mermaid, "text/plain");
            })
          }
        />
      </div>
    </div>
  );
}

function ExportMenu({
  svg,
  png,
  mermaid,
}: {
  svg: () => void;
  png: () => void;
  mermaid: () => void;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger render={<Button size="icon-sm" variant="ghost" aria-label="Export" />}>
        <Download aria-hidden />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem onClick={svg}>SVG</DropdownMenuItem>
        <DropdownMenuItem onClick={png}>PNG</DropdownMenuItem>
        <DropdownMenuItem onClick={mermaid}>Mermaid</DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

const FIXED = { draggable: false, connectable: false } as const;

/** The architecture view's nodes and lines (see the module), laid out by ELK by rows. */
function useSystem(
  spec: Spec,
  edges: readonly SpecEdge[],
  on: boolean,
  added?: ReadonlySet<string>,
  openable?: ReadonlyMap<string, number>,
  onToggle?: (id: string) => void,
) {
  const key = useMemo(
    () =>
      JSON.stringify([
        spec.nodes.map((n) => [n.id, n.layer, n.parent]),
        edges.map((e) => [e.from, e.to]),
      ]),
    [spec.nodes, edges],
  );
  // The spec and lines drawn are the ones laid out (the last, until ELK is done with these).
  const done = useLaidFor(key, () => systemGraph(spec, edges), on, { spec, edges });
  const placed = useMemo(() => (done ? placedSystem(done.input.spec, done.laid) : null), [done]);
  const shown = done?.input.spec ?? spec;
  const drawn = done?.input.edges ?? edges;
  const nodes = useMemo((): Node[] => {
    if (!placed) return [];
    const left = placed.left - ROW_LABEL_WIDTH - ROW_LABEL_GAP;
    const labels: Node<RowLabelData>[] = placed.rows.map((row) => ({
      id: `row:${row.row.row}`,
      type: "row",
      position: { x: left, y: row.y },
      data: { row: row.row, height: row.height },
      selectable: false,
      focusable: false,
      ...FIXED,
    }));
    // An open part holds its modules: drawn before them (React Flow places a node in its
    // parent), its size the one its modules made.
    const open = (node: SpecNode) => placed.sizes[node.id] !== undefined;
    const parts = shown.nodes.filter((node) => !node.parent);
    const boxes: Node[] = parts.map((node): Node<SystemData> | Node<PartData> => {
      const position = placed.at[node.id] ?? { x: 0, y: 0 };
      const opens = openable?.get(node.id) ?? 0;
      if (open(node)) {
        const size = placed.sizes[node.id] ?? { width: 0, height: 0 };
        return {
          id: node.id,
          type: "part",
          position,
          style: { width: size.width, height: size.height },
          data: { node, ...size, onToggle },
          ...FIXED,
        };
      }
      return {
        id: node.id,
        type: "system",
        position,
        data: { node, added: added?.has(node.id) ?? false, opens, onToggle },
        ...FIXED,
      };
    });
    const inside: Node<SystemData>[] = shown.nodes.flatMap((node) =>
      node.parent
        ? [
            {
              id: node.id,
              type: "system",
              parentId: node.parent,
              extent: "parent" as const,
              position: placed.at[node.id] ?? { x: 0, y: 0 },
              data: { node, added: added?.has(node.id) ?? false, opens: 0 },
              ...FIXED,
            },
          ]
        : [],
    );
    return [...labels, ...boxes, ...inside];
  }, [placed, shown.nodes, added, openable, onToggle]);
  const lines = useMemo(
    (): Edge[] =>
      drawn.map((edge, i) => ({
        id: `e${String(i)}`,
        source: edge.from,
        target: edge.to,
        type: "route",
        data: {
          points: placed?.routes[`e${String(i)}`] ?? [],
          label: edge.label ?? (edge.verified ? undefined : edge.inferred?.reason),
          verified: edge.verified,
        },
        style: edgeStyle(edge),
        markerEnd: { type: MarkerType.ArrowClosed, color: edge.verified ? VERIFIED : INFERRED },
        className: edge.verified ? "verified" : "inferred",
      })),
    [drawn, placed],
  );
  return { placed: placed?.at ?? null, system: placed, nodes, lines };
}

/** The ER view's tables and relations. */
function useEr(spec: Spec, edges: readonly SpecEdge[], on: boolean, added?: ReadonlySet<string>) {
  const key = useMemo(
    () =>
      JSON.stringify([
        spec.nodes.map((n) => [n.id, n.members?.length]),
        edges.map((e) => [e.from, e.to]),
      ]),
    [spec.nodes, edges],
  );
  const placed = useElk(key, () => erGraph(spec, edges), on);
  const byId = useMemo(() => new Map(spec.nodes.map((n) => [n.id, n])), [spec.nodes]);
  const nodes = useMemo(
    (): Node<TableData>[] =>
      spec.nodes.map((node) => ({
        id: node.id,
        type: "table",
        position: placed?.[node.id] ?? { x: 0, y: 0 },
        data: { node, added: added?.has(node.id) ?? false },
        ...FIXED,
      })),
    [placed, spec.nodes, added],
  );
  const lines = useMemo(
    (): Edge[] =>
      edges.map((edge, i) => {
        const ends = relationEnds(edge, byId.get(edge.to));
        const column = ends.sourceHandle.slice("out:".length);
        const key = byId.get(edge.from)?.members?.find((m) => m.name === column);
        return {
          id: `r${String(i)}`,
          source: edge.from,
          target: edge.to,
          ...ends,
          type: "smoothstep",
          pathOptions: { borderRadius: 8, offset: 24 },
          ...relationMarkers(edge.type, key?.nullable ?? false),
          style: { stroke: "var(--text-muted)", strokeWidth: 1.5 },
          className: "relation",
        };
      }),
    [edges, byId],
  );
  return { placed, nodes, lines };
}

/** The flowchart's steps and lines. */
function useFlow(
  spec: Spec,
  edges: readonly SpecEdge[],
  direction: FlowDirection,
  on: boolean,
  added?: ReadonlySet<string>,
) {
  const key = useMemo(
    () =>
      JSON.stringify([spec.nodes.map((n) => n.id), edges.map((e) => [e.from, e.to]), direction]),
    [spec.nodes, edges, direction],
  );
  const placed = useElk(key, () => elkGraph(spec, edges, direction), on);
  const steps = useMemo(() => stepOrder(spec, edges), [spec, edges]);
  const ends = useMemo(() => flowEnds(spec, edges), [spec, edges]);
  const vertical = direction === "DOWN";
  const nodes = useMemo(
    (): Node<BlueprintData>[] =>
      spec.nodes.map((node) => ({
        id: node.id,
        type: "blueprint",
        position: placed?.[node.id] ?? { x: 0, y: 0 },
        data: {
          node,
          added: added?.has(node.id) ?? false,
          vertical,
          step: steps.get(node.id),
          end: ends.get(node.id),
        },
        ...FIXED,
      })),
    [placed, spec.nodes, added, vertical, steps, ends],
  );
  const lines = useMemo(
    (): Edge[] =>
      edges.map((edge, i) => ({
        id: `e${String(i)}`,
        source: edge.from,
        target: edge.to,
        label: edge.label ?? (edge.verified ? undefined : edge.inferred?.reason),
        style: edgeStyle(edge),
        markerEnd: { type: MarkerType.ArrowClosed, color: edge.verified ? VERIFIED : INFERRED },
        labelStyle: { fill: "var(--text-muted)", fontSize: 11 },
        labelBgStyle: { fill: "var(--surface-1)" },
        className: edge.verified ? "verified" : "inferred",
      })),
    [edges],
  );
  return { placed, nodes, lines };
}

function Canvas({
  spec,
  edges,
  mermaid,
  title,
  selected,
  onSelect,
  added,
  selectedEdge = null,
  onSelectEdge,
  view = "flowchart",
  initialDirection = "DOWN",
  openable,
  onToggle,
  every,
  onEvery,
}: CanvasProps) {
  const architecture = view === "architecture";
  const er = view === "er";
  const [direction, setDirection] = useState<FlowDirection>(initialDirection);
  const system = useSystem(spec, edges, architecture, added, openable, onToggle);
  const schema = useEr(spec, edges, er, added);
  const flowchart = useFlow(spec, edges, direction, !architecture && !er, added);
  const shown = architecture ? system : er ? schema : flowchart;
  const placed = shown.placed;
  const flow = useReactFlow();
  const vertical = direction === "DOWN";
  // A picked box or line lights up with what it touches; the rest dims (the architecture's and
  // the schema's: a flowchart's steps all stay in view).
  const focus = useMemo(
    () => (architecture || er ? focusOf(edges, selected, selectedEdge) : null),
    [architecture, er, edges, selected, selectedEdge],
  );
  const nodes = useMemo(
    () =>
      shown.nodes.map((node) => {
        const lit = !focus || node.type === "row" || focus.nodes.has(node.id);
        const picked = node.id === selected;
        return picked || !lit
          ? {
              ...node,
              ...(picked ? { selected: true } : {}),
              ...(lit ? {} : { style: { ...node.style, opacity: DIM } }),
            }
          : node;
      }),
    [shown.nodes, selected, focus],
  );
  const lines = useMemo(
    () =>
      shown.lines.map((line, i) => {
        if (!focus) return line;
        const lit = focus.edges.has(i);
        return {
          ...line,
          style: { ...line.style, opacity: lit ? 1 : DIM, ...(lit ? { strokeWidth: 2.25 } : {}) },
          zIndex: lit ? 1 : 0,
        };
      }),
    [shown.lines, focus],
  );
  useEffect(() => {
    // Again whenever the layout changes (turned), once the nodes are drawn where it put them.
    if (!placed) return;
    const frame = requestAnimationFrame(() => void flow.fitView({ padding: 0.15 }));
    return () => {
      cancelAnimationFrame(frame);
    };
  }, [placed, flow]);

  const svgOf = async (at: Readonly<Record<string, Placed>>) => {
    const made = await exporting();
    if (architecture && system.system) return made.exportSystemSvg(spec, edges, system.system);
    if (er) return made.exportErSvg(spec, edges, at);
    return made.exportSvg(spec, edges, at);
  };
  const exports = {
    svg: () => {
      if (placed)
        void Promise.all([exporting(), svgOf(placed)]).then(([{ download }, svg]) => {
          download(`${title}.svg`, svg, "image/svg+xml");
        });
    },
    png: () => {
      if (placed)
        void Promise.all([exporting(), svgOf(placed)]).then(
          async ([{ download, svgToPng }, svg]) => {
            download(`${title}.png`, await svgToPng(svg));
          },
        );
    },
    mermaid: () => {
      void exporting().then(({ download }) => {
        download(`${title}.mmd`, mermaid, "text/plain");
      });
    },
  };

  if (placed === null) {
    // Laid out first: drawn before ELK has placed them, every node would sit on the first.
    return (
      <div
        className="flex h-full min-h-[28rem] w-full items-center justify-center text-sm text-fg-muted"
        role="status"
      >
        Laying out the diagram…
      </div>
    );
  }
  return (
    <div className="relative h-full min-h-[28rem] w-full" data-testid="diagram-canvas">
      {er ? <RelationMarkers /> : null}
      <ReactFlow
        nodes={nodes}
        edges={lines}
        nodeTypes={NODE_TYPES}
        edgeTypes={EDGE_TYPES}
        onNodeClick={(_, node) => {
          if (node.type === "row") return;
          onSelectEdge?.(null);
          onSelect(spec.nodes.find((n) => n.id === node.id) ?? null);
        }}
        onEdgeClick={(_, edge) => {
          const index = Number(edge.id.slice(1));
          if (!onSelectEdge || !Number.isInteger(index)) return;
          onSelect(null);
          onSelectEdge(index);
        }}
        onPaneClick={() => {
          onSelect(null);
          onSelectEdge?.(null);
        }}
        nodesDraggable={false}
        nodesConnectable={false}
        // An edge does nothing when focused (the outline lists every one): Tab goes node to node.
        edgesFocusable={false}
        fitView
        fitViewOptions={{ padding: 0.15 }}
        proOptions={{ hideAttribution: true }}
        minZoom={0.1}
        aria-label="Diagram"
      >
        <Background variant={BackgroundVariant.Dots} gap={18} size={1} color="var(--line-strong)" />
        {/* A small diagram is all in view: no minimap over its boxes. */}
        {spec.nodes.length > MINIMAP_FROM ? (
          <MiniMap
            pannable
            zoomable
            nodeColor={(node) => {
              if (node.type === "row") return "transparent";
              const held = (node.data as { node: SpecNode }).node;
              if (node.type === "system" || node.type === "part") return colorOf(held);
              if (node.type === "table") return laneOf("db").color;
              return laneOf(held.layer).color;
            }}
            className="!bg-surface-2"
            // What is outside the view, dimmed in the theme's own background (React Flow's default
            // is a light grey, a pale block on the dark theme).
            maskColor="color-mix(in oklch, var(--bg) 65%, transparent)"
            ariaLabel="Minimap"
          />
        ) : null}
      </ReactFlow>
      <div
        className="absolute top-3 left-1/2 flex -translate-x-1/2 items-center gap-0.5 rounded-lg border border-line bg-surface-1/80 p-1 shadow-sm backdrop-blur"
        role="toolbar"
        aria-label="Diagram tools"
      >
        {architecture && onEvery ? (
          <Button
            size="icon-sm"
            variant={every ? "secondary" : "ghost"}
            aria-label={every ? "Only the main lines" : "Every dependency"}
            aria-pressed={every ?? false}
            title={every ? "Only the main lines" : "Every dependency (imports, references)"}
            onClick={() => {
              onEvery(!every);
            }}
          >
            <Network aria-hidden />
          </Button>
        ) : null}
        {architecture || er ? null : (
          <Button
            size="icon-sm"
            variant="ghost"
            aria-label={vertical ? "Flow left to right" : "Flow top to bottom"}
            onClick={() => {
              setDirection(vertical ? "RIGHT" : "DOWN");
            }}
          >
            {vertical ? <ArrowRight aria-hidden /> : <ArrowDown aria-hidden />}
          </Button>
        )}
        <Button
          size="icon-sm"
          variant="ghost"
          aria-label="Fit to view"
          onClick={() => void flow.fitView({ padding: 0.15 })}
        >
          <Maximize aria-hidden />
        </Button>
        <Button
          size="icon-sm"
          variant="ghost"
          aria-label="Zoom in"
          onClick={() => void flow.zoomIn()}
        >
          <Plus aria-hidden />
        </Button>
        <Button
          size="icon-sm"
          variant="ghost"
          aria-label="Zoom out"
          onClick={() => void flow.zoomOut()}
        >
          <Minus aria-hidden />
        </Button>
        <ExportMenu svg={exports.svg} png={exports.png} mermaid={exports.mermaid} />
      </div>
    </div>
  );
}
