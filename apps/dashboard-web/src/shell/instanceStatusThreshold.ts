// The reader's alert threshold for the instance-status footer line:
// a preference of this browser, persisted the same way
// `infra/i18n/locale.ts` persists the display language — read straight off
// `window.localStorage` under a versioned key, written through the single
// exported setter, and observed through a subscribe/notify pair a component
// reads with `useSyncExternalStore`. It is not a scoped catalog field: no
// Job, Task, or connection owns it, and it never reaches a backend.
//
// Unlike `locale.ts` this keeps no in-memory copy of the value: the setting
// is a bare number, which `useSyncExternalStore` compares by value, so
// re-reading storage on every call is both simpler and needs no test-only
// reset hook to stay accurate when a test writes the key directly.
export const INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY =
  "perdura.dashboard.instanceStatusAlertThreshold.v1";

export const DEFAULT_INSTANCE_STATUS_ALERT_THRESHOLD_PERCENT = 80;

const MIN_THRESHOLD_PERCENT = 1;
const MAX_THRESHOLD_PERCENT = 100;

const listeners = new Set<() => void>();

function clampThreshold(value: number): number {
  if (!Number.isFinite(value)) {
    return DEFAULT_INSTANCE_STATUS_ALERT_THRESHOLD_PERCENT;
  }
  const rounded = Math.round(value);
  return Math.min(MAX_THRESHOLD_PERCENT, Math.max(MIN_THRESHOLD_PERCENT, rounded));
}

export function getInstanceStatusAlertThreshold(): number {
  if (typeof window === "undefined") {
    return DEFAULT_INSTANCE_STATUS_ALERT_THRESHOLD_PERCENT;
  }
  const stored = window.localStorage.getItem(INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY);
  if (stored === null) {
    return DEFAULT_INSTANCE_STATUS_ALERT_THRESHOLD_PERCENT;
  }
  const parsed = Number(stored);
  return Number.isFinite(parsed)
    ? clampThreshold(parsed)
    : DEFAULT_INSTANCE_STATUS_ALERT_THRESHOLD_PERCENT;
}

/** The single writer. Nothing else touches the storage key. */
export function setInstanceStatusAlertThreshold(nextThreshold: number): void {
  if (typeof window === "undefined") {
    return;
  }
  const clamped = clampThreshold(nextThreshold);
  window.localStorage.setItem(INSTANCE_STATUS_ALERT_THRESHOLD_STORAGE_KEY, String(clamped));
  for (const listener of listeners) {
    listener();
  }
}

export function subscribeInstanceStatusAlertThreshold(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
