import { useCallback, useSyncExternalStore } from "react";

/** How a document preview sits on the page: a side panel, a centred dialog or the whole window. */
export type DocumentView = "side" | "centred" | "full";

export const DOCUMENT_VIEWS: readonly DocumentView[] = ["side", "centred", "full"];

const STORAGE_KEY = "perdura.documentPreviewView";
const DEFAULT_VIEW: DocumentView = "centred";
const listeners = new Set<() => void>();
let current: DocumentView | null = null;

function isDocumentView(value: unknown): value is DocumentView {
  return DOCUMENT_VIEWS.some((view) => view === value);
}

function readStored(): DocumentView {
  try {
    const stored = globalThis.localStorage.getItem(STORAGE_KEY);
    return isDocumentView(stored) ? stored : DEFAULT_VIEW;
  } catch {
    return DEFAULT_VIEW;
  }
}

function snapshot(): DocumentView {
  current ??= readStored();
  return current;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/** The remembered preview view, shared by every document preview and kept per person. */
export function useDocumentView(): readonly [DocumentView, (view: DocumentView) => void] {
  const view = useSyncExternalStore(subscribe, snapshot, () => DEFAULT_VIEW);
  const choose = useCallback((next: DocumentView) => {
    current = next;
    try { globalThis.localStorage.setItem(STORAGE_KEY, next); } catch { /* the choice still holds for this session */ }
    listeners.forEach((listener) => listener());
  }, []);
  return [view, choose];
}

/** Test seam: forget the in-memory choice so the next read consults storage again. */
export function resetDocumentViewForTest(): void {
  current = null;
  listeners.forEach((listener) => listener());
}
