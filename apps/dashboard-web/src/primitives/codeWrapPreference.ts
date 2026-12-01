const STORAGE_KEY = "perdura.code-wrap.v1";
const listeners = new Set<() => void>();

/** Whether code wraps: this browser's own reading preference, shared by every dialog. */
export function getCodeWrap(): boolean {
  return window.localStorage.getItem(STORAGE_KEY) === "true";
}

export function setCodeWrap(wrap: boolean): void {
  window.localStorage.setItem(STORAGE_KEY, String(wrap));
  for (const listener of listeners) listener();
}

export function subscribeCodeWrap(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}
