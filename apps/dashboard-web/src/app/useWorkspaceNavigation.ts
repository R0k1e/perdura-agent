import { useWorkspaceShellStore } from "./workspaceShellStore";
import { useCallback, useContext, useRef } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import type { DashboardWorkspaceDirectoryViewOutput, DashboardPersonalContextViewOutput } from "@/generated/ui/schemas";
import { queryKeys } from "@/infra/query/keys";
import type { ContextFocus, ContextPage, ContextTarget, ContextPreview } from "./contextTarget";
import { hasContextDetailOverlay, isContextPreviewFocus } from "./contextTarget";
import { useWorkspaceStore, type WorkspaceState, type WorkspaceCenterKind } from "./workspaceStore";
import { normalizeWorkspaceSnapshot, readWorkspaceHistoryState, writeWorkspaceUrl, type HistoryMode, type WorkspaceUrlSnapshot } from "./workspaceUrlState";

export function snapshotFromWorkspace(workspace: WorkspaceState): WorkspaceUrlSnapshot {
  return {
    center: workspace.activeCenterKind,
    contextTarget: workspace.selectedContextTarget,
    contextPage: workspace.selectedContextPage,
    contextFocus: workspace.contextFocus,
    preview: workspace.preview,
    receiptDates: workspace.receiptDates,
    searchQuery: workspace.searchQuery,
    searchOpen: workspace.searchOpen,
    settingsSection: workspace.selectedSettingsSection,
    pluginTarget: workspace.selectedPluginTarget,
  };
}

export function useWorkspaceNavigation() {
  const { openConversation } = useWorkspaceShellStore();
  const queryClient = useContext(QueryClientContext);
  const pendingPreviewClose = useRef<{ preview: ContextPreview; promise: Promise<unknown> } | null>(null);
  // `body` commits an evidence or application focus to the page body instead of previewing it above the current one.
  const commitWorkspaceSnapshot = useCallback((requested: WorkspaceUrlSnapshot, mode: HistoryMode, body = false) => {
    const previous = snapshotFromWorkspace(useWorkspaceStore.getState());
    const destination = normalizeWorkspaceSnapshot(requested);
    const requestedTarget = destination.contextTarget;
    const requestedFocus = destination.contextFocus;
    const normalized = mode === "push" && !body && !destination.searchOpen && requestedTarget !== null && requestedFocus !== null && isContextPreviewFocus(requestedTarget, requestedFocus)
      ? normalizeWorkspaceSnapshot({ ...previous, preview: { target: requestedTarget, focus: requestedFocus } })
      : destination;
    // A conversation is never the page body: it opens in the chat column. A
    // workspace's conversation also shows that workspace unless it is already
    // shown; the Personal Agent's leaves the page where it is.
    const conversationTarget = normalized.center === "work" && normalized.contextPage === "conversation" ? normalized.contextTarget : null;
    if (conversationTarget !== null) {
      openConversation(conversationTarget, normalized.contextFocus);
      const personal = queryClient?.getQueryData<DashboardPersonalContextViewOutput>(queryKeys.personalContext(conversationTarget.connectionId));
      const shown = (previous.center === "work" || previous.center === "app") && previous.contextTarget?.connectionId === conversationTarget.connectionId && previous.contextTarget.contextId === conversationTarget.contextId;
      if (mode === "push" && (shown || personal?.context_id === conversationTarget.contextId)) {
        if (previous.searchOpen || previous.preview != null || hasContextDetailOverlay(previous.contextTarget, previous.contextFocus)) {
          const contextFocus = hasContextDetailOverlay(previous.contextTarget, previous.contextFocus) ? null : previous.contextFocus;
          const uncovered = { ...previous, contextFocus, searchOpen: false, preview: null };
          useWorkspaceStore.setState({ contextFocus, searchOpen: false, preview: null });
          writeWorkspaceUrl(uncovered, "replace");
        }
        return;
      }
    }
    const snapshot = conversationTarget !== null ? { ...normalized, contextTarget: { ...conversationTarget, inferenceId: null }, contextPage: "progress" as const, contextFocus: null } : normalized;
    useWorkspaceStore.setState((state) => ({
      navigationRevision: state.navigationRevision + 1,
      activeCenterKind: snapshot.center,
      selectedContextTarget: snapshot.contextTarget,
      selectedContextPage: snapshot.contextPage,
      contextFocus: snapshot.contextFocus,
      preview: snapshot.preview ?? null,
      receiptDates: snapshot.receiptDates,
      searchQuery: snapshot.searchQuery,
      searchOpen: snapshot.searchOpen === true,
      selectedSettingsSection: snapshot.settingsSection,
      selectedPluginTarget: snapshot.pluginTarget,
    }));
    const inferencePageFromPreview = snapshot.preview === null && snapshot.contextPage === "records" && snapshot.contextFocus === null && previous.preview?.focus.kind === "inference" && previous.preview.target.inferenceId === snapshot.contextTarget?.inferenceId && previous.preview.target.contextId === snapshot.contextTarget.contextId && previous.preview.target.connectionId === snapshot.contextTarget.connectionId;
    writeWorkspaceUrl(snapshot, mode, mode === "push" ? { hadPriorFocus: previous.contextFocus !== null, ...(inferencePageFromPreview ? { inferencePageFromPreview: true } : {}), ...(snapshot.searchOpen && !previous.searchOpen ? { searchOverlayEntry: true } : {}), ...(snapshot.preview != null ? { previewOverlayEntry: true } : {}) } : undefined);
  }, [openConversation, queryClient]);
  const snapshotFromCurrentWorkspace = useCallback(() => snapshotFromWorkspace(useWorkspaceStore.getState()), []);
  const openCenter = useCallback((center: WorkspaceCenterKind, mode: HistoryMode = "push", overrides?: Partial<WorkspaceUrlSnapshot>) => {
    commitWorkspaceSnapshot({ ...snapshotFromCurrentWorkspace(), ...overrides, center, searchOpen: false, preview: null }, mode);
  }, [commitWorkspaceSnapshot, snapshotFromCurrentWorkspace]);
  const openContext = useCallback((target: ContextTarget, page: ContextPage = "progress", focus: ContextFocus | null = null, body = false) => {
    const current = snapshotFromCurrentWorkspace();
    const personal = queryClient?.getQueryData<DashboardPersonalContextViewOutput>(queryKeys.personalContext(target.connectionId));
    if (!body && target.contextId !== personal?.context_id && page === "progress" && (focus?.kind === "receipt" || focus?.kind === "submission")) {
      const directory = queryClient?.getQueryData<DashboardWorkspaceDirectoryViewOutput>(queryKeys.contextDirectory(target.connectionId));
      const workspace = directory?.items.find(item => item.layer === "workspace" && (item.context_id === target.contextId || item.descendant_context_ids?.includes(target.contextId)));
      const overview = { ...target, contextId: workspace?.context_id ?? target.contextId, inferenceId: null };
      const overviewShown = current.center === "work" && current.contextPage === "progress" && current.contextTarget?.connectionId === overview.connectionId && current.contextTarget?.contextId === overview.contextId;
      // Opening a receipt from the dated list keeps the workspace conversation out of the preview.
      if (!overviewShown && !(current.center === "receipts" && focus.kind === "receipt")) {
        commitWorkspaceSnapshot({ ...current, center: "work", contextTarget: overview, contextPage: "progress", contextFocus: null, searchOpen: false, preview: { target, focus } }, "push", true);
        return;
      }
    }
    commitWorkspaceSnapshot({ ...current, center: "work", contextTarget: target, contextPage: page, contextFocus: focus, searchOpen: false, preview: null }, "push", body);
  }, [commitWorkspaceSnapshot, queryClient, snapshotFromCurrentWorkspace]);
  // A workspace's app as its own page.
  const openApp = useCallback((target: ContextTarget, applicationId: string) => {
    commitWorkspaceSnapshot({ ...snapshotFromCurrentWorkspace(), center: "app", contextTarget: { ...target, inferenceId: null }, contextPage: "progress", contextFocus: { kind: "application", applicationId }, searchOpen: false, preview: null }, "push", true);
  }, [commitWorkspaceSnapshot, snapshotFromCurrentWorkspace]);
  const openPersonalPage = useCallback((center: "home" | "work") => {
    openCenter(center, "push", { contextTarget: null, contextPage: "progress", contextFocus: null });
  }, [openCenter]);
  const openSearch = useCallback(() => {
    const current = snapshotFromCurrentWorkspace();
    if (!current.searchOpen) commitWorkspaceSnapshot({ ...current, searchOpen: true, preview: null }, "push");
  }, [commitWorkspaceSnapshot, snapshotFromCurrentWorkspace]);
  const search = useCallback((searchQuery: string) => commitWorkspaceSnapshot({ ...snapshotFromCurrentWorkspace(), searchOpen: true, searchQuery }, "replace"), [commitWorkspaceSnapshot, snapshotFromCurrentWorkspace]);
  const closeSearch = useCallback(() => {
    if (readWorkspaceHistoryState()?.searchOverlayEntry) window.history.back();
    else commitWorkspaceSnapshot({ ...snapshotFromCurrentWorkspace(), searchOpen: false }, "replace");
  }, [commitWorkspaceSnapshot, snapshotFromCurrentWorkspace]);
  const openPlugin = useCallback((name: string, mode: HistoryMode = "push") => openCenter("settings", mode, { settingsSection: "plugins", pluginTarget: name }), [openCenter]);
  const focusContext = useCallback((focus: ContextFocus | null, mode: HistoryMode = "push") => commitWorkspaceSnapshot({ ...snapshotFromCurrentWorkspace(), contextFocus: focus }, mode), [commitWorkspaceSnapshot, snapshotFromCurrentWorkspace]);
  const goBack = useCallback(() => window.history.back(), []);
  const closePreview = useCallback(() => {
    const closing = snapshotFromCurrentWorkspace();
    const preview = closing.preview;
    if (preview == null || pendingPreviewClose.current?.preview === preview) return;
    const closingUrl = window.location.href;
    const clearPreview = () => {
      const current = snapshotFromCurrentWorkspace();
      if (current.preview === preview && window.location.href === closingUrl) commitWorkspaceSnapshot({ ...current, preview: null }, "replace");
    };
    const navigation = window.navigation;
    if (!readWorkspaceHistoryState()?.previewOverlayEntry || !navigation?.canGoBack) { clearPreview(); return; }
    try {
      const traversal = navigation.back();
      const promise = Promise.all([traversal.committed, traversal.finished]);
      pendingPreviewClose.current = { preview, promise };
      void promise.catch(clearPreview).finally(() => { if (pendingPreviewClose.current?.promise === promise) pendingPreviewClose.current = null; });
    } catch { clearPreview(); }
  }, [commitWorkspaceSnapshot, snapshotFromCurrentWorkspace]);
  const goForward = useCallback(() => window.history.forward(), []);
  const hasReturnableFocus = useCallback(() => readWorkspaceHistoryState()?.hadPriorFocus ?? false, []);
  return { openSearch, closeSearch, closePreview, search, commitWorkspaceSnapshot, openCenter, openContext, openApp, openPersonalPage, openPlugin, focusContext, goBack, goForward, hasReturnableFocus, snapshotFromWorkspace: snapshotFromCurrentWorkspace };
}
