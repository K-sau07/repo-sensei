/**
 * An architecture opened part by part (6.7). A whole app's spec holds its parts, the modules a
 * part of several opens into (each with its ``parent``), the lines between parts, and the lines
 * of the modules (an end of each is a module). What is drawn:
 *
 * - the parts, and the modules of each open one, inside it;
 * - a part's line while both its ends are closed; with an end open, the modules' own lines
 *   stand for it, each end drawn at the nearest box shown (a module of a closed part at its
 *   part), lines landing on one box joined and counted;
 * - a line no module's stands for (who uses the app) stays, at the open part's edge;
 * - lines that only depend (imports, references, renders, inherits) only when every one is
 *   asked for: the whiteboard's lines are requests, messages, calls, reads and writes, and
 *   what the app uses outside it;
 * - of an open part's modules' lines, its requests and the :data:`MODULE_LINES` strongest
 *   others (every one when asked for), so an open part reads, not a tangle.
 */
import type { Spec, SpecEdge, SpecNode } from "@/lib/api/diagrams";

export interface Opened {
  spec: Spec;
  edges: SpecEdge[];
}

/** An open part's modules' lines drawn besides its requests (every one when asked for). */
export const MODULE_LINES = 20;

/** The order a joined line takes its kind from: the strongest of its lines'. */
const RELATIONS = ["requests", "messages", "calls", "stores", "uses", "depends"];

function rank(edge: SpecEdge): number {
  const at = RELATIONS.indexOf(edge.relation ?? "");
  return at < 0 ? RELATIONS.length : at;
}

/** Each part's modules (a part with none opens into nothing). */
export function modulesOf(spec: Spec): Map<string, SpecNode[]> {
  const held = new Map<string, SpecNode[]>();
  for (const node of spec.nodes) {
    if (!node.parent) continue;
    held.set(node.parent, [...(held.get(node.parent) ?? []), node]);
  }
  return held;
}

/** ``12 calls`` → 12; ``calls`` → 1. */
function counted(label: string | null): number {
  const n = /^(\d+) /.exec(label ?? "");
  return n ? Number(n[1]) : 1;
}

function said(label: string | null, n: number): string | null {
  if (label === null) return null;
  const verb = label.replace(/^\d+ /, "");
  return n > 1 ? `${String(n)} ${verb}` : verb;
}

/** Lines landing on the same two boxes, as one: the strongest kind's, its count summed, the
 * code behind each kept (the first few). */
function joined(lines: readonly SpecEdge[]): SpecEdge {
  const sorted = [...lines].sort((a, b) => rank(a) - rank(b));
  const first = sorted[0];
  if (!first) throw new Error("no line to join");
  if (sorted.length === 1) return first;
  const strongest = sorted.filter((e) => rank(e) === rank(first));
  const sure = strongest.find((e) => e.verified);
  const n = strongest.reduce((sum, e) => sum + counted(e.label), 0);
  return {
    ...(sure ?? first),
    label: said(first.label, n),
    verified: sure !== undefined,
    confidence: Math.max(...sorted.map((e) => e.confidence ?? 0)),
    count: sorted.reduce((sum, e) => sum + (e.count ?? 0), 0),
    samples: sorted.flatMap((e) => e.samples ?? []).slice(0, 6),
  };
}

/** What is drawn with ``open`` parts open (see the module); ``every``: every dependency too. A
 * spec of no modules (a flow, an ER diagram, an architecture drawn before 6.7) is as it was,
 * but for the lines that only depend. */
export function openedView(
  spec: Spec,
  edges: readonly SpecEdge[],
  open: ReadonlySet<string>,
  every: boolean,
): Opened {
  const parent = new Map<string, string>();
  for (const node of spec.nodes) if (node.parent) parent.set(node.id, node.parent);
  const wanted = (edge: SpecEdge) => every || edge.relation !== "depends";
  if (parent.size === 0) {
    return { spec, edges: edges.filter(wanted) };
  }
  const shown = (id: string): string => {
    const up = parent.get(id);
    return up !== undefined && !open.has(up) ? up : id;
  };
  const top = (id: string): string => parent.get(id) ?? id;
  const inner = (edge: SpecEdge) => parent.has(edge.from) || parent.has(edge.to);
  // The pairs of parts the modules' lines stand for.
  // (Those drawn: a part's line no shown module line stands for stays.)
  const covered = new Set(
    edges.filter((e) => inner(e) && wanted(e)).map((e) => `${top(e.from)}\u0000${top(e.to)}`),
  );
  const lines = new Map<string, SpecEdge[]>();
  const add = (edge: SpecEdge) => {
    const key = `${edge.from}\u0000${edge.to}`;
    lines.set(key, [...(lines.get(key) ?? []), edge]);
  };
  for (const edge of edges) {
    if (!wanted(edge)) continue;
    if (inner(edge)) {
      const from = shown(edge.from);
      const to = shown(edge.to);
      if (from === to || (!parent.has(from) && !parent.has(to))) continue;
      add({ ...edge, from, to });
    } else if (!open.has(edge.from) && !open.has(edge.to)) {
      add(edge);
    } else if (!covered.has(`${edge.from}\u0000${edge.to}`)) {
      add(edge);
    }
  }
  let drawn = [...lines.values()].map(joined);
  if (!every) {
    // Each open part's strongest module lines, its requests always.
    const dropped = new Set<SpecEdge>();
    for (const part of open) {
      const touching = drawn.filter(
        (e) => parent.get(e.from) === part || parent.get(e.to) === part,
      );
      const others = touching
        .filter((e) => e.relation !== "requests")
        .sort((a, b) => rank(a) - rank(b) || (b.count ?? 0) - (a.count ?? 0));
      for (const e of others.slice(MODULE_LINES)) dropped.add(e);
    }
    drawn = drawn.filter((e) => !dropped.has(e));
  }
  return {
    spec: { ...spec, nodes: spec.nodes.filter((n) => !n.parent || open.has(n.parent)) },
    edges: drawn,
  };
}
