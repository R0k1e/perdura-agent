import { create } from "zustand";
import type { ContextFocus, ContextPage, ContextTarget, ContextPreview } from "./contextTarget";
import { readWorkspaceUrlSnapshot, type WorkspaceUrlSnapshot } from "./workspaceUrlState";

export type WorkspaceCenterKind = "home" | "work" | "settings" | "receipts" | "apps" | "app" | "history" | "setup";

export type WorkspaceState = {
  navigationRevision: number;
  activeCenterKind: WorkspaceCenterKind;
  selectedContextTarget: ContextTarget | null;
  selectedContextPage: ContextPage;
  contextFocus: ContextFocus | null;
  preview: ContextPreview | null;
  receiptDates: WorkspaceUrlSnapshot["receiptDates"];
  searchQuery: string;
  searchOpen: boolean;
  selectedSettingsSection: string | null;
  selectedPluginTarget: string | null;
  setActiveCenterKind: (center: WorkspaceCenterKind) => void;
  setContextSelection: (target: ContextTarget | null, page: ContextPage, focus: ContextFocus | null) => void;
  setSearchQuery: (query: string) => void;
  setSelectedSettingsSection: (section: string | null) => void;
  setSelectedPluginTarget: (plugin: string | null) => void;
};

const initial = typeof window === "undefined" ? readWorkspaceUrlSnapshot("") : readWorkspaceUrlSnapshot(window.location.search, "home", window.location.hash);

export const useWorkspaceStore = create<WorkspaceState>((set) => ({
  navigationRevision: 0,
  activeCenterKind: initial.center,
  selectedContextTarget: initial.contextTarget,
  selectedContextPage: initial.contextPage,
  contextFocus: initial.contextFocus,
  preview: initial.preview ?? null,
  receiptDates: initial.receiptDates,
  searchQuery: initial.searchQuery,
  searchOpen: initial.searchOpen === true,
  selectedSettingsSection: initial.settingsSection,
  selectedPluginTarget: initial.pluginTarget,
  setActiveCenterKind: (activeCenterKind) => set({ activeCenterKind }),
  setContextSelection: (selectedContextTarget, selectedContextPage, contextFocus) => set({ selectedContextTarget, selectedContextPage, contextFocus }),
  setSearchQuery: (searchQuery) => set({ searchQuery }),
  setSelectedSettingsSection: (selectedSettingsSection) => set({ selectedSettingsSection }),
  setSelectedPluginTarget: (selectedPluginTarget) => set({ selectedPluginTarget }),
}));
