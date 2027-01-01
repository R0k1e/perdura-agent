import { useLayoutEffect, useRef, useState } from "react";
import type { DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";
import type { WorkHistorySelection } from "@/app/contextTarget";

export function historyReadingKey(connectionId: string | null, contextId: string | null, selection: WorkHistorySelection) {
  return JSON.stringify([connectionId, contextId, selection.filter, selection.dates, selection.range, selection.workItemId, selection.eventId, selection.presentation]);
}

type RecordPosition = { id: string; live: boolean };
type Reading = { key: string; ids: Set<string>; anchor: { id: string; top: number } | null };

/** A mounted activity page retains its visible record through refreshes, never follows live updates. */
export function useHistoryReadingPosition(key: string, records: readonly RecordPosition[], runs: readonly DashboardInferenceSummaryViewOutput[] | null | undefined) {
  const ref = useRef<HTMLDivElement>(null);
  const reading = useRef<Reading | null>(null);
  const [unseen, setUnseen] = useState(0);
  const [away, setAway] = useState(false);
  const jump = () => {
    const scroller = ref.current?.closest<HTMLElement>(".product-page");
    if (scroller == null) return;
    scroller.scrollTop = 0;
    if (reading.current !== null) reading.current.anchor = null;
    setUnseen(0);
    setAway(false);
  };
  useLayoutEffect(() => {
    const scroller = ref.current?.closest<HTMLElement>(".product-page");
    if (scroller == null) return;
    const nodes = ref.current?.querySelectorAll<HTMLElement>("[data-record-key]") ?? [];
    const capture = () => {
      const state = reading.current;
      if (state === null) return;
      const viewportTop = scroller.getBoundingClientRect().top;
      let low = 0;
      let high = nodes.length;
      while (low < high) {
        const middle = Math.floor((low + high) / 2);
        if (nodes[middle]!.getBoundingClientRect().bottom <= viewportTop) low = middle + 1;
        else high = middle;
      }
      const first = nodes[low];
      state.anchor = first === undefined ? null : { id: first.dataset.recordKey!, top: first.getBoundingClientRect().top };
    };
    const state = reading.current;
    if (state === null || state.key !== key) {
      reading.current = { key, ids: new Set(records.map(record => record.id)), anchor: null };
      scroller.scrollTop = 0;
      setUnseen(0);
      setAway(false);
    } else {
      const added = records.filter(record => !state.ids.has(record.id) && record.live).length;
      state.ids = new Set(records.map(record => record.id));
      if (scroller.scrollTop > 32) {
        const anchor = state.anchor;
        if (anchor !== null) {
          const retained = [...nodes].find(node => node.dataset.recordKey === anchor.id);
          if (retained !== undefined) scroller.scrollTop += retained.getBoundingClientRect().top - anchor.top;
        }
        if (added > 0) setUnseen(count => count + added);
      } else setUnseen(0);
    }
    capture();
    const save = () => {
      const awayFromNewest = scroller.scrollTop > 32;
      setAway(awayFromNewest);
      if (!awayFromNewest) setUnseen(0);
      capture();
    };
    let mounted = true;
    const recaptureAfterDisclosure = () => {
      // Native capture phase precedes the shared disclosure's anchor restoration.
      queueMicrotask(() => { if (mounted) capture(); });
    };
    scroller.addEventListener("scroll", save, { passive: true });
    scroller.addEventListener("toggle", recaptureAfterDisclosure, true);
    return () => {
      mounted = false;
      scroller.removeEventListener("scroll", save);
      scroller.removeEventListener("toggle", recaptureAfterDisclosure, true);
    };
  }, [key, records, runs]);
  return { ref, away, unseen, jump };
}
