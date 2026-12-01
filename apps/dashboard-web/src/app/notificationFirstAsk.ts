// Whether this device has been asked to show system notifications. Platform
// permission needs a gesture, so the Dashboard asks once, at the moment a
// notification would first have a purpose: a request that needs the person, or
// a job left running while the page is hidden. The answer is a fact of this
// device, kept beside the other browser preferences, and never reaches a
// backend: a decline does not change the shared notification setting.
export const NOTIFICATION_FIRST_ASK_STORAGE_KEY = "perdura.dashboard.notificationFirstAsk.v1";

type FirstAskAnswer = "enabled" | "declined";

const listeners = new Set<() => void>();
let wanted = false;

function notify(): void {
  listeners.forEach((listener) => listener());
}

function storedAnswer(): FirstAskAnswer | null {
  if (typeof window === "undefined") return null;
  try {
    const value = window.localStorage.getItem(NOTIFICATION_FIRST_ASK_STORAGE_KEY);
    return value === "enabled" || value === "declined" ? value : null;
  } catch {
    return null;
  }
}

/** True when this device chose Enable; until then an unasked permission is not reported as a failure. */
export function notificationFirstAskEnabled(): boolean {
  return storedAnswer() === "enabled";
}

/** True once a purpose has appeared and this device has not answered yet. */
export function notificationFirstAskPending(): boolean {
  return wanted && storedAnswer() === null;
}

/** A purpose appeared; the banner shows if this device was never asked. */
export function requestNotificationFirstAsk(): void {
  if (wanted || storedAnswer() !== null) return;
  wanted = true;
  notify();
}

/** The single writer. Either answer is final for this device. */
export function answerNotificationFirstAsk(answer: FirstAskAnswer): void {
  try {
    window.localStorage.setItem(NOTIFICATION_FIRST_ASK_STORAGE_KEY, answer);
  } catch {
    // An unwritable store still hides the banner for this page's lifetime.
  }
  wanted = false;
  notify();
}

export function subscribeNotificationFirstAsk(listener: () => void): () => void {
  listeners.add(listener);
  const onStorage = (event: StorageEvent) => {
    if (event.key === NOTIFICATION_FIRST_ASK_STORAGE_KEY || event.key === null) listener();
  };
  window.addEventListener("storage", onStorage);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", onStorage);
  };
}
