"use client";

/**
 * Which of an architecture's parts are open, and whether every dependency is drawn (6.7): what
 * the canvas and the panels beside it show (:func:`openedView`), its lines numbered as drawn.
 * Any other diagram is as it is.
 */
import { useCallback, useMemo, useState } from "react";

import type { Spec, SpecEdge } from "@/lib/api/diagrams";
import { modulesOf, openedView } from "@/lib/diagrams/open-parts";

export function useOpenParts(spec: Spec, edges: readonly SpecEdge[]) {
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set());
  const [every, setEvery] = useState(false);
  const architecture = spec.kind === "architecture";
  const shown = useMemo(
    () => (architecture ? openedView(spec, edges, open, every) : { spec, edges: [...edges] }),
    [architecture, spec, edges, open, every],
  );
  const openable = useMemo(
    () => new Map([...modulesOf(spec)].map(([part, held]) => [part, held.length])),
    [spec],
  );
  const toggle = useCallback((id: string) => {
    setOpen((before) => {
      const after = new Set(before);
      if (after.has(id)) after.delete(id);
      else after.add(id);
      return after;
    });
  }, []);
  return { ...shown, open, toggle, openable, every, setEvery, architecture };
}
