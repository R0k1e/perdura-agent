import { canonicalContextPage, normalizeContextPage, readContextFocus, readContextPreview, type ContextFocus, type ContextPage, type ContextTarget, type ContextPreview } from "./contextTarget";
import type { WorkspaceCenterKind } from "./workspaceStore";

export type HistoryMode = "push" | "replace";
export type WorkspaceHistoryState = Readonly<{ hadPriorFocus: boolean; searchOverlayEntry?: boolean; previewOverlayEntry?: boolean; inferencePageFromPreview?: boolean }>;

export type WorkspaceUrlSnapshot = Readonly<{
  center: WorkspaceCenterKind;
  contextTarget: ContextTarget | null;
  contextPage: ContextPage;
  contextFocus: ContextFocus | null;
  preview?: ContextPreview | null;
  searchQuery: string;
  searchOpen?: boolean;
  settingsSection: string | null;
  pluginTarget: string | null;
  receiptDates?: ReceiptDateRange | "all" | null;
}>;

type ReceiptDateRange = Readonly<{ from: string; through: string }>;

function readReceiptDates(from: string | null, through: string | null): ReceiptDateRange | null {
  const valid = (day: string | null): day is string => {
    if (day === null || !/^\d{4}-\d{2}-\d{2}$/.test(day) || day < "1970-01-01") return false;
    const date = new Date(`${day}T00:00:00Z`);
    return Number.isFinite(date.getTime()) && date.toISOString().startsWith(day);
  };
  return valid(from) && valid(through) && from <= through ? { from, through } : null;
}

const RETIRED_BRIEFING_SECTIONS = /^#briefing-(results|deliveries|progress|requests|confirmations|running|alerts)$/;
const CENTERS: readonly WorkspaceCenterKind[] = ["home", "work", "settings", "receipts", "apps", "app", "history", "setup"];

export function normalizeWorkspaceSnapshot(snapshot: WorkspaceUrlSnapshot): WorkspaceUrlSnapshot {
  const searchOpen = snapshot.searchOpen === true;
  // An app page is one workspace's app, read on its own.
  if (snapshot.center === "app") {
    const target = snapshot.contextTarget === null ? null : { ...snapshot.contextTarget, inferenceId: null };
    const focus = target !== null && snapshot.contextFocus?.kind === "application" ? snapshot.contextFocus : null;
    if (focus === null) return normalizeWorkspaceSnapshot({ ...snapshot, center: "apps", contextTarget: null, contextFocus: null });
    return { ...snapshot, preview: snapshot.preview ?? null, searchOpen, receiptDates: null, contextTarget: target, contextPage: "progress", contextFocus: focus, searchQuery: searchOpen ? snapshot.searchQuery : "", settingsSection: null, pluginTarget: null };
  }
  const target = snapshot.center === "work" ? snapshot.contextTarget : null;
  const focus = snapshot.center === "history" && snapshot.contextFocus?.kind === "history" && snapshot.contextFocus.workItemId === null && snapshot.contextFocus.eventId === null ? snapshot.contextFocus : target === null || ((snapshot.contextFocus?.kind === "memory" || snapshot.contextFocus?.kind === "memory_index") && target.inferenceId !== null) || (snapshot.contextFocus?.kind === "inference" && target.inferenceId === null) ? null : snapshot.contextFocus;
  return {
    ...snapshot,
    preview: snapshot.preview ?? null,
    searchOpen,
    receiptDates: snapshot.center === "receipts" ? snapshot.receiptDates ?? null : null,
    contextTarget: target,
    contextPage: target === null ? "progress" : snapshot.contextPage,
    contextFocus: focus,
    searchQuery: searchOpen ? snapshot.searchQuery : "",
    settingsSection: snapshot.center === "settings" || (snapshot.center === "work" && snapshot.contextPage === "settings" && target !== null) ? snapshot.settingsSection : null,
    pluginTarget: snapshot.center === "settings" && snapshot.settingsSection === "plugins" ? snapshot.pluginTarget : null,
  };
}

export function readWorkspaceUrlSnapshot(search: string, defaultCenter: WorkspaceCenterKind = "home", hash = ""): WorkspaceUrlSnapshot {
  const query = new URLSearchParams(search);
  const requestedCenter = query.get("center");
  const from = query.get("from") ?? query.get("date");
  const retiredBriefing = requestedCenter === "briefing" || requestedCenter === "daily-briefing"
    || ((requestedCenter === null || requestedCenter === "home") && (from !== null || RETIRED_BRIEFING_SECTIONS.test(hash)));
  const center = retiredBriefing || requestedCenter === "results" ? "receipts"
    : requestedCenter === "search" ? "home"
    : CENTERS.find(candidate => candidate === requestedCenter) ?? defaultCenter;
  const connectionId = query.get("connection");
  const contextId = query.get("context");
  const target = (center === "work" || center === "app") && connectionId && contextId ? { connectionId, contextId, inferenceId: query.get("inference") || query.get("run") || null } : null;
  const contextFocus = readContextFocus(query.get("item"), target);
  const historyDates = contextFocus?.kind === "history" ? contextFocus.dates : null;
  const receiptDates = center === "receipts"
    ? (from === "all" ? "all" : readReceiptDates(from, query.get("through") ?? from) ?? readReceiptDates(historyDates?.from ?? null, historyDates?.through ?? null))
    : null;
  return normalizeWorkspaceSnapshot({
    center,
    receiptDates,
    contextTarget: target,
    contextPage: canonicalContextPage(normalizeContextPage(query.get("page")), contextFocus),
    contextFocus,
    preview: readContextPreview(query.get("preview")),
    searchQuery: query.get("q") ?? "",
    searchOpen: query.get("search") === "1" || query.get("center") === "search",
    settingsSection: query.get("section") || null,
    pluginTarget: query.get("plugin") || null,
  });
}

export function buildWorkspaceSearch(snapshot: WorkspaceUrlSnapshot): string {
  const selection = normalizeWorkspaceSnapshot(snapshot);
  const query = new URLSearchParams();
  if (selection.center !== "home") query.set("center", selection.center);
  if (selection.contextTarget !== null) {
    query.set("connection", selection.contextTarget.connectionId);
    query.set("context", selection.contextTarget.contextId);
    if (selection.contextTarget.inferenceId !== null) query.set("inference", selection.contextTarget.inferenceId);
    if (selection.contextPage !== "progress") query.set("page", selection.contextPage);
    if (selection.contextFocus !== null) query.set("item", JSON.stringify(selection.contextFocus));
  }
  if (selection.center === "receipts" && selection.receiptDates != null) {
    if (selection.receiptDates === "all") query.set("from", "all");
    else {
      query.set("from", selection.receiptDates.from);
      query.set("through", selection.receiptDates.through);
    }
  }
  if (selection.center === "history" && selection.contextFocus !== null) query.set("item", JSON.stringify(selection.contextFocus));
  if (selection.preview != null) query.set("preview", JSON.stringify(selection.preview));
  if (selection.searchOpen) query.set("search", "1");
  if (selection.searchQuery !== "") query.set("q", selection.searchQuery);
  if (selection.settingsSection !== null) query.set("section", selection.settingsSection);
  if (selection.pluginTarget !== null) query.set("plugin", selection.pluginTarget);
  const search = query.toString();
  return search === "" ? "" : `?${search}`;
}

export function readWorkspaceHistoryState(): WorkspaceHistoryState | null {
  const state: unknown = window.history.state;
  return typeof state === "object" && state !== null && "hadPriorFocus" in state && typeof state.hadPriorFocus === "boolean" ? { hadPriorFocus: state.hadPriorFocus, ...("searchOverlayEntry" in state && state.searchOverlayEntry === true ? { searchOverlayEntry: true } : {}), ...("previewOverlayEntry" in state && state.previewOverlayEntry === true ? { previewOverlayEntry: true } : {}), ...(("inferencePageFromPreview" in state && state.inferencePageFromPreview === true) || ("runPageFromPreview" in state && state.runPageFromPreview === true) ? { inferencePageFromPreview: true } : {}) } : null;
}

export function writeWorkspaceUrl(snapshot: WorkspaceUrlSnapshot, mode: HistoryMode, historyState?: WorkspaceHistoryState): void {
  const hash = RETIRED_BRIEFING_SECTIONS.test(window.location.hash) ? "" : window.location.hash;
  const url = `${window.location.pathname}${buildWorkspaceSearch(snapshot)}${hash}`;
  if (mode === "push") window.history.pushState(historyState ?? null, "", url);
  else window.history.replaceState(historyState ?? window.history.state, "", url);
}
