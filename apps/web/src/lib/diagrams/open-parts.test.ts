import { describe, expect, it } from "vitest";

import { lineOf } from "@/components/diagrams/connection-panel";
import type { Spec, SpecEdge, SpecNode } from "@/lib/api/diagrams";
import { exportSystemSvg } from "@/lib/diagrams/export";

import { layout } from "./elk-layout";
import { modulesOf, openedView } from "./open-parts";
import { placedSystem, systemGraph } from "./system-layout";

function node(id: string, layer: string, extra: Partial<SpecNode> = {}): SpecNode {
  return { id, label: id, layer, kind: layer, citation: null, ...extra };
}

function line(from: string, to: string, extra: Partial<SpecEdge> = {}): SpecEdge {
  return {
    from,
    to,
    type: "calls",
    label: "calls",
    verified: true,
    confidence: 0.9,
    provenance: "graph",
    inferred: null,
    relation: "calls",
    ...extra,
  };
}

// A web app requesting an API of two modules (routes calling crud), a worker calling crud, the
// API storing in PostgreSQL; the worker imports the web app's types (only a dependency).
const SPEC: Spec = {
  title: "Architecture",
  kind: "architecture",
  nodes: [
    node("actor:user", "actor"),
    node("part:web", "frontend"),
    node("part:api", "api"),
    node("part:worker", "worker"),
    node("module:api/routes", "api", { kind: "module", parent: "part:api" }),
    node("module:api/crud", "api", { kind: "module", parent: "part:api" }),
    node("outside:postgresql", "outside", { kind: "database" }),
  ],
  edges: [
    line("actor:user", "part:web", { verified: false, relation: "uses", label: "uses" }),
    line("part:web", "part:api", { relation: "requests", label: "4 HTTP requests" }),
    line("part:worker", "part:web", { relation: "depends", label: "2 imports" }),
    line("part:worker", "part:api", { label: "3 calls" }),
    line("part:api", "outside:postgresql", { relation: "stores", label: "5 reads and writes" }),
    line("part:web", "module:api/routes", { relation: "requests", label: "3 HTTP requests" }),
    line("part:web", "module:api/crud", {
      relation: "requests",
      label: "HTTP requests",
      verified: false,
      inferred: { reason: "the requests' URLs match these endpoints only in part" },
    }),
    line("module:api/routes", "module:api/crud", { label: "6 calls" }),
    line("part:worker", "module:api/crud", { label: "3 calls" }),
    line("module:api/crud", "outside:postgresql", {
      relation: "stores",
      label: "5 reads and writes",
    }),
  ],
};

const pairs = (edges: readonly SpecEdge[]) => edges.map((e) => `${e.from} → ${e.to}`).sort();

describe("an architecture opened part by part", () => {
  it("closed, shows the parts and the whiteboard's lines, not the dependencies", () => {
    const { spec, edges } = openedView(SPEC, SPEC.edges, new Set(), false);
    expect(spec.nodes.map((n) => n.id)).not.toContain("module:api/routes");
    expect(pairs(edges)).toEqual([
      "actor:user → part:web",
      "part:api → outside:postgresql",
      "part:web → part:api",
      "part:worker → part:api",
    ]);
    expect(edges.find((e) => e.from === "part:web")?.relation).toBe("requests");
    // Every dependency asked for: the imports line too.
    const every = openedView(SPEC, SPEC.edges, new Set(), true).edges;
    expect(pairs(every)).toContain("part:worker → part:web");
  });

  it("open, shows its modules and their own lines in place of the part's", () => {
    const { spec, edges } = openedView(SPEC, SPEC.edges, new Set(["part:api"]), false);
    expect(spec.nodes.filter((n) => n.parent).map((n) => n.id)).toEqual([
      "module:api/routes",
      "module:api/crud",
    ]);
    expect(pairs(edges)).toEqual([
      "actor:user → part:web", // no module's line stands for it: kept
      "module:api/crud → outside:postgresql",
      "module:api/routes → module:api/crud",
      "part:web → module:api/crud",
      "part:web → module:api/routes",
      "part:worker → module:api/crud",
    ]);
    const unsure = edges.find((e) => e.to === "module:api/crud" && e.from === "part:web");
    expect(unsure?.verified).toBe(false);
    expect(modulesOf(SPEC).get("part:api")).toHaveLength(2);
  });

  it("joins lines landing on the same boxes, the strongest kind's count summed", () => {
    // Two modules of a closed part requesting one module of an open one: one line.
    const spec: Spec = {
      ...SPEC,
      nodes: [
        ...SPEC.nodes,
        node("module:web/pages", "frontend", { kind: "module", parent: "part:web" }),
        node("module:web/hooks", "frontend", { kind: "module", parent: "part:web" }),
      ],
      edges: [
        line("module:web/pages", "module:api/routes", {
          relation: "requests",
          label: "2 HTTP requests",
        }),
        line("module:web/hooks", "module:api/routes", {
          relation: "requests",
          label: "3 HTTP requests",
        }),
        line("module:web/hooks", "module:api/routes", { relation: "depends", label: "imports" }),
      ],
    };
    const { edges } = openedView(spec, spec.edges, new Set(["part:api"]), true);
    expect(edges).toHaveLength(1);
    expect(edges[0]).toMatchObject({
      from: "part:web",
      to: "module:api/routes",
      relation: "requests",
      label: "5 HTTP requests",
    });
  });

  it("lays an open part out round its modules, in its row, each line routed", async () => {
    const { spec, edges } = openedView(SPEC, SPEC.edges, new Set(["part:api"]), false);
    const placed = placedSystem(spec, await layout(systemGraph(spec, edges)));
    const api = placed.at["part:api"];
    const size = placed.sizes["part:api"];
    const routes = placed.at["module:api/routes"];
    if (!api || !size || !routes) throw new Error("not laid out");
    // A module is placed in its part, below its name.
    expect(routes.x).toBeGreaterThan(0);
    expect(routes.y).toBeGreaterThanOrEqual(56);
    expect(size.height).toBeGreaterThan(routes.y);
    // Rows still top to bottom; the worker no line from the web reaches stays in its row.
    const y = (id: string) => placed.at[id]?.y ?? -1;
    expect(y("part:web")).toBeLessThan(api.y);
    expect(api.y + size.height).toBeLessThanOrEqual(y("part:worker"));
    expect(y("part:worker")).toBeLessThan(y("outside:postgresql"));
    expect(Object.keys(placed.routes)).toHaveLength(edges.length);
    // Exported, a module is drawn inside its part.
    const svg = exportSystemSvg(spec, edges, placed);
    expect(svg).toContain(">module:api/routes<");
  });

  it("finds a walkthrough step's line through an open part", () => {
    const { spec, edges } = openedView(SPEC, SPEC.edges, new Set(["part:api"]), false);
    // The part's line is gone (its modules' stand for it): the step lands on one of those.
    const at = lineOf(edges, "part:worker", "part:api", spec.nodes);
    expect(edges[at]).toMatchObject({ from: "part:worker", to: "module:api/crud" });
    expect(lineOf(edges, "part:worker", "part:web", spec.nodes)).toBe(-1);
  });

  it("keeps a part's line when only hidden module lines would stand for it", () => {
    const spec: Spec = {
      ...SPEC,
      edges: [
        line("part:worker", "part:api", { label: "3 calls" }),
        line("part:worker", "module:api/crud", { relation: "depends", label: "imports" }),
      ],
    };
    const { edges } = openedView(spec, spec.edges, new Set(["part:api"]), false);
    expect(pairs(edges)).toEqual(["part:worker → part:api"]);
  });
});
