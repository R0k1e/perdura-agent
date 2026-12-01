import { create } from "zustand";

/** The docked conversation's own state: who is reading, never what is read, so it stays out of the URL. */
const STORAGE_KEY = "perdura.agent-panel";
export const AGENT_PANEL_DEFAULT_WIDTH = 390;
export const AGENT_PANEL_MIN_WIDTH = 320;
export const AGENT_PANEL_MAX_WIDTH = 720;
// The page beside the column keeps at least this much width while the divider moves.
export const AGENT_PANEL_MIN_PAGE_WIDTH = 600;

// Where the column docks it opens as it was left, open by default; a sheet
// would cover the page, so it starts closed until the person opens it.
type StoredPanel = Readonly<{ open: boolean; width: number }>;

// Where the column docks beside the page; below it the column is a bottom sheet.
const DOCKED_QUERY = "(min-width: 701px)";

function docked(): boolean {
  return window.matchMedia?.(DOCKED_QUERY).matches ?? false;
}

function readStoredPanel(): StoredPanel {
  try {
    const value: unknown = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "null");
    if (typeof value === "object" && value !== null && "version" in value && value.version === 1
      && "open" in value && typeof value.open === "boolean"
      && "width" in value && typeof value.width === "number" && value.width >= AGENT_PANEL_MIN_WIDTH && value.width <= AGENT_PANEL_MAX_WIDTH) {
      return { open: value.open && docked(), width: value.width };
    }
  } catch { /* An unreadable value is discarded whole. */ }
  return { open: docked(), width: AGENT_PANEL_DEFAULT_WIDTH };
}

function writeStoredPanel(panel: StoredPanel): void {
  try { window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ version: 1, ...panel })); } catch { /* A refused write keeps the live state. */ }
}

type AgentPanelState = StoredPanel & {
  setOpen: (open: boolean) => void;
  // `persist` is false while the divider is still moving.
  setWidth: (width: number, persist?: boolean) => void;
};

export const useAgentPanelStore = create<AgentPanelState>((set, get) => ({
  ...(typeof window === "undefined" ? { open: false, width: AGENT_PANEL_DEFAULT_WIDTH } : readStoredPanel()),
  setOpen: (open) => {
    set({ open });
    writeStoredPanel({ open, width: get().width });
  },
  setWidth: (width, persist = true) => {
    const clamped = Math.round(Math.min(AGENT_PANEL_MAX_WIDTH, Math.max(AGENT_PANEL_MIN_WIDTH, width)));
    set({ width: clamped });
    if (persist) writeStoredPanel({ open: get().open, width: clamped });
  },
}));
