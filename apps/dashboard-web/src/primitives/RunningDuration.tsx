import { useRef, useSyncExternalStore, type ReactNode } from "react";
import { formatSpan } from "./span";

const listeners = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | undefined;
let tick = 0;
const subscribe = (listener: () => void) => {
  listeners.add(listener);
  timer ??= setInterval(() => { tick += 1; for (const notify of listeners) notify(); }, 1000);
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) { clearInterval(timer); timer = undefined; }
  };
};
const snapshot = () => tick;

/** Server observations correct the clock; monotonic time advances it between reads and never runs it backwards. */
export function useRunningDuration(startedAt: number, observedAt: number, receivedAt: number): number {
  useSyncExternalStore(subscribe, snapshot, snapshot);
  const shown = useRef({ startedAt, ms: 0 });
  const anchor = useRef({ observedAt, receivedAt, local: performance.now() - (Date.now() - receivedAt) });
  if (anchor.current.observedAt !== observedAt || anchor.current.receivedAt !== receivedAt) anchor.current = { observedAt, receivedAt, local: performance.now() - (Date.now() - receivedAt) };
  const ms = Math.max(0, (observedAt - startedAt) * 1000 + performance.now() - anchor.current.local);
  if (shown.current.startedAt !== startedAt) shown.current = { startedAt, ms };
  else shown.current.ms = Math.max(shown.current.ms, ms);
  return shown.current.ms;
}

export function RunningDuration({ startedAt, observedAt, receivedAt, children }: { startedAt: number; observedAt: number; receivedAt: number; children?: (duration: string) => ReactNode }) {
  const elapsed = useRunningDuration(startedAt, observedAt, receivedAt);
  // A running counter reads in the shared span format, like every settled duration.
  const duration = formatSpan(elapsed / 1000);
  return <time dateTime={`PT${Math.floor(elapsed / 1000)}S`}>{children === undefined ? duration : children(duration)}</time>;
}
