// @vitest-environment jsdom

import { act, useSyncExternalStore, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { InstancePluginSettingsSurface } from "./InstancePluginSettingsSurface";
import type { DashboardPluginCatalogView } from "@/generated/ui/schemas";

// The compact type filter renders through the shared `Select` primitive, which positions its
// popover through floating-ui (observes element size) and scrolls the active
// option into view on open — jsdom implements neither.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const mockUsePluginCatalogQuery = vi.fn();
const mockActivatePlugin = vi.fn();
const mockDeactivatePlugin = vi.fn();
const mockRemovePlugin = vi.fn();
const mockInvalidateQueries = vi.fn();
const workspaceListeners = new Set<() => void>();
let workspace = {
  selectedContextTarget: {
    connectionId: "backend-a",
    contextId: "context-123",
    inferenceId: "run-9",
  } as
    | { connectionId: string; contextId: string; inferenceId?: string }
    | null,
  selectedPluginTarget: null as string | null,
};

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: scopedApi,
  }),
}));
vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({ activeConnection: { id: "backend-a" } }),
}));
vi.mock("@/app/workspaceStore", () => ({
  useWorkspaceStore: (select: (state: typeof workspace) => unknown) => useSyncExternalStore(
    (listener) => { workspaceListeners.add(listener); return () => workspaceListeners.delete(listener); },
    () => select(workspace),
  ),
}));
vi.mock("@/app/useWorkspaceNavigation", () => ({
  useWorkspaceNavigation: () => ({
    commitWorkspaceSnapshot: (snapshot: { pluginTarget?: string | null }) => {
      workspace = { ...workspace, selectedPluginTarget: snapshot.pluginTarget ?? null };
      workspaceListeners.forEach((listener) => listener());
    },
    snapshotFromWorkspace: () => ({ pluginTarget: workspace.selectedPluginTarget }),
  }),
}));
vi.mock("@/shell/DocumentCenterSurface", () => ({
  DocumentCenterSurface: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
vi.mock("@tanstack/react-query", () => ({
  useQueryClient: () => ({ invalidateQueries: mockInvalidateQueries }),
  useMutation: () => ({ error: null, isPending: false, mutate: vi.fn() }),
}));
vi.mock("./pluginRouteQueries", () => ({
  usePluginDependencyQuery: () => ({ data: undefined }),
  pluginCatalogQueryKey: (...parts: unknown[]) => parts,
  usePluginCatalogQuery: (...args: unknown[]) => mockUsePluginCatalogQuery(...args),
  usePluginConfigurationQuery: () => ({
    data: {
      config_state: "ready",
      editor_kind: "generic",
      name: "plugin",
      optional: [],
      required: [],
    },
    error: null,
    isLoading: false,
    refetch: vi.fn(),
  }),
  // The per-surface-category detail aggregate is a separate concern from this
  // file's binding-matrix/config assertions, so it stays in its own
  // not-loaded state here rather than fetching real detail data.
  usePluginDetailQuery: () => ({
    data: undefined,
    isError: true,
    isLoading: false,
  }),
  usePluginAssetQuery: () => ({
    data: undefined,
    isError: false,
    isLoading: false,
  }),
  usePluginPortsQuery: () => ({
    data: undefined,
    isError: false,
    isLoading: false,
  }),
}));
vi.mock("@/generated/ui/client", () => ({
  activatePluginUiApiV1PluginsNameVersionActivatePost: (...args: unknown[]) =>
    mockActivatePlugin(...args),
  deactivatePluginUiApiV1PluginsNameDeactivatePost: (...args: unknown[]) =>
    mockDeactivatePlugin(...args),
  removePluginUiApiV1PluginsNameVersionDelete: (...args: unknown[]) =>
    mockRemovePlugin(...args),
}));

const scopedApi = {
  rootUrl: () => "",
  url: (path: string) => path,
  fetch: (input: RequestInfo | URL, init?: RequestInit) => globalThis.fetch(input, init),
};

function catalog(): DashboardPluginCatalogView {
  return {
    packages: [
      {
        name: "builtin-tool",
        latest_version: "1.0.0",
        versions: [{
          version: "1.0.0",
          description: "Built-in tool",
          display_description: "Built-in tool",
          artifact_location: "builtin",
          components: [],
          removable: false,
          content_digest: "a".repeat(64),
          surfaces: ["tool"],
        }],
      },
      {
        name: "shared-provider",
        latest_version: "2.0.0",
        versions: [{
          version: "2.0.0",
          description: "Shared provider",
          display_description: "Shared provider",
          artifact_location: "catalog",
          components: [],
          removable: false,
          content_digest: "b".repeat(64),
          surfaces: ["provider"],
        }],
      },
    ],
    bindings: {
      instance: [{
        name: "shared-provider",
        version: "2.0.0",
        content_digest: "b".repeat(64),
        load_state: "failed",
        config_state: "required",
        enabled_surfaces: ["provider"],
      }],
    },
  };
}

function query(data: DashboardPluginCatalogView | undefined = catalog()) {
  return {
    data,
    error: null,
    isLoading: data === undefined,
    refetch: vi.fn(),
  };
}

describe("InstancePluginSettingsSurface", () => {
  it("keeps one Instance catalog content tree across repeated entries", async () => {
    const globalContainer = document.createElement("div");
    const scopedContainer = document.createElement("div");
    document.body.append(globalContainer, scopedContainer);
    const globalRoot = createRoot(globalContainer);
    const scopedRoot = createRoot(scopedContainer);

    await act(async () => {
      globalRoot.render(<InstancePluginSettingsSurface />);
      scopedRoot.render(<InstancePluginSettingsSurface />);
    });

    for (const container of [globalContainer, scopedContainer]) {
      expect(container.querySelector(".plugin-settings-header .plugin-catalog-head")).not.toBeNull();
      expect(container.querySelector(".plugins-shell > .rail-detail-surface")).not.toBeNull();
      expect(container.querySelectorAll(".rail-detail-pane--rail")).toHaveLength(1);
      expect(container.querySelectorAll(".rail-detail-pane--detail")).toHaveLength(1);
      expect(container.querySelector(".plugin-catalog-head")).not.toBeNull();
      expect(container.querySelector(".plugin-catalog-toolbar")).not.toBeNull();
      expect(
        container.querySelector(".plugin-catalog-pane .plugin-catalog-toolbar"),
      ).toBeNull();
      expect(container.querySelector(".plugin-catalog-list")).not.toBeNull();
    }

    await act(async () => {
      globalRoot.unmount();
      scopedRoot.unmount();
    });
    globalContainer.remove();
    scopedContainer.remove();
  });

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
    workspace = {
      selectedContextTarget: {
        connectionId: "backend-a",
        contextId: "context-123",
        inferenceId: "run-9",
      },
      selectedPluginTarget: null,
    };
    mockUsePluginCatalogQuery.mockReturnValue(query());
    mockActivatePlugin.mockResolvedValue({});
    mockDeactivatePlugin.mockResolvedValue({});
    mockRemovePlugin.mockResolvedValue({
      name: "shared-provider",
      version: "2.0.0",
      refusal: null,
    });
    mockInvalidateQueries.mockResolvedValue(undefined);
  });

  afterEach(() => {
    document.body.innerHTML = "";
    vi.clearAllMocks();
  });

  it("retains an addressed plugin through loading and failed catalog reads, then opens its exact detail", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    workspace.selectedPluginTarget = "shared-provider";
    const refetch = vi.fn();
    mockUsePluginCatalogQuery.mockReturnValue({ data: undefined, error: null, isLoading: true, refetch });
    await act(async () => root.render(<InstancePluginSettingsSurface />));
    expect(workspace.selectedPluginTarget).toBe("shared-provider");
    expect(container.querySelector(".plugin-detail-region")?.textContent).toContain(t("plugins.catalog.loading"));
    expect(container.querySelector(".plugin-catalog-pane")?.querySelector(".loading-indicator")).toBeNull();

    mockUsePluginCatalogQuery.mockReturnValue({ data: undefined, error: new Error("Catalog unavailable"), isLoading: false, refetch });
    await act(async () => root.render(<InstancePluginSettingsSurface />));
    expect(workspace.selectedPluginTarget).toBe("shared-provider");
    const detail = container.querySelector(".plugin-detail-region");
    expect(detail?.textContent).toContain("Catalog unavailable");
    const retry = [...(detail?.querySelectorAll<HTMLButtonElement>("button") ?? [])].find((button) => button.textContent === t("plugins.catalog.retry"));
    await act(async () => retry?.click());
    expect(refetch).toHaveBeenCalledOnce();
    expect([...container.querySelectorAll("button")].filter((button) => button.textContent === t("plugins.catalog.retry"))).toHaveLength(1);

    mockUsePluginCatalogQuery.mockReturnValue(query());
    await act(async () => root.render(<InstancePluginSettingsSurface />));
    expect(workspace.selectedPluginTarget).toBe("shared-provider");
    expect(container.querySelector("#plugin-detail-heading")?.textContent).toBe("shared-provider");
    expect(container.querySelector(".plugins-shell")?.getAttribute("data-compact-detail-open")).toBe("true");
    const back = container.querySelector<HTMLButtonElement>(".plugin-detail-pane .plugin-detail-back");
    expect(back?.textContent).toBe(t("plugins.detail.back"));
    await act(async () => back?.click());
    expect(workspace.selectedPluginTarget).toBeNull();
    expect(container.querySelector(".plugin-catalog-toolbar")).not.toBeNull();
    await act(async () => root.unmount());
  });

  it("states no total the reader cannot select, and leaves location to the shell", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    mockUsePluginCatalogQuery.mockReturnValue({
      data: undefined,
      error: null,
      isLoading: true,
      refetch: vi.fn(),
    });
    await act(async () => root.render(<InstancePluginSettingsSurface />));

    // The summary row is gone: its numbers had no filter behind them, and the
    // ones that did are now on the filter itself.
    expect(container.querySelector(".plugins-summary")).toBeNull();
    expect(container.querySelector("#plugin-detail-heading")).toBeNull();

    await act(async () => root.unmount());
  });

  it("keeps the catalog lifecycle at Instance scope when a Context Run is selected", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));

    expect(container.textContent).not.toContain("Job context-123 · Task run-9");
    expect(
      [...container.querySelectorAll('thead th')].map(
        (cell) => cell.textContent,
      ),
    ).toEqual(["Version", "Instance"]);

    await act(async () => root.unmount());
  });

  it("keeps the Instance binding column when the selected Context Run changes", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    workspace = {
      selectedContextTarget: { connectionId: "backend-a", contextId: "context-123" },
      selectedPluginTarget: null,
    };
    await act(async () => root.render(<InstancePluginSettingsSurface />));

    expect(
      [...container.querySelectorAll('thead th')].map(
        (cell) => cell.textContent,
      ),
    ).toEqual(["Version", "Instance"]);

    workspace = {
      selectedContextTarget: {
        connectionId: "backend-a",
        contextId: "context-123",
        inferenceId: "run-9",
      },
      selectedPluginTarget: null,
    };
    await act(async () => root.render(<InstancePluginSettingsSurface />));

    expect(
      [...container.querySelectorAll('thead th')].map(
        (cell) => cell.textContent,
      ),
    ).toEqual(["Version", "Instance"]);

    await act(async () => root.unmount());
  });

  it("reports the actual Instance binding state independently of Context selection", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));

    const options = container.querySelectorAll<HTMLButtonElement>('[role="option"]');
    expect(options).toHaveLength(2);
    expect(options[0]?.getAttribute("aria-selected")).toBe("true");
    expect(container.querySelector("#plugin-detail-heading")?.textContent).toBe("builtin-tool");

    await act(async () => options[1]?.click());
    expect(container.querySelector("#plugin-detail-heading")?.textContent).toBe("shared-provider");
    // A Context-owned binding must not be reported as Instance runtime state.
    expect(
      [...container.querySelectorAll("thead th")].map((cell) => cell.textContent),
    ).toEqual(["Version", "Instance"]);
    expect(container.querySelector('[data-scope="task"]')).toBeNull();

    await act(async () => root.unmount());
  });

  // Every status segment selects exactly the packages its Instance binding
  // state describes.
  it("applies each status segment exactly", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));

    const visibleByStatus: Record<string, string[]> = {};
    for (const chip of [...container.querySelectorAll<HTMLButtonElement>("[data-filter-status]")]) {
      await act(async () => chip.click());
      visibleByStatus[chip.dataset.filterStatus ?? ""] = visibleRowNames(container);
    }
    expect(visibleByStatus).toEqual({
      all: ["builtin-tool", "shared-provider"],
      needs_attention: ["shared-provider"],
      disabled: ["builtin-tool"],
    });

    await act(async () => root.unmount());
  });

  it("opens the import panel from the header and closes the list with the defaults note", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));

    const scroll = container.querySelector(".plugin-catalog-scroll");
    expect(scroll?.lastElementChild?.matches(".plugin-catalog-note")).toBe(true);
    const browse = container.querySelector<HTMLButtonElement>(".plugin-settings-header .plugin-package-import");
    expect(browse?.textContent).toBe(t("plugins.catalog.import"));
    await act(async () => browse?.click());
    expect(document.querySelector('[role="dialog"]')).not.toBeNull();

    await act(async () => root.unmount());
  });

  it("returns compact navigation focus to the selected row without resetting filters", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));
    const search = container.querySelector<HTMLInputElement>('input[type="search"]');
    if (search === null) {
      throw new Error("Plugin search input was not rendered");
    }
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        "value",
      )?.set;
      setter?.call(search, "provider");
      search.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const selectedRow = container.querySelector<HTMLButtonElement>(
      '[data-plugin-name="shared-provider"]',
    );
    await act(async () => selectedRow?.click());
    const back = container.querySelector<HTMLButtonElement>(".plugin-detail-pane .plugin-detail-back");
    await act(async () => back?.click());
    await act(async () => Promise.resolve());

    expect(document.activeElement).toBe(selectedRow);
    expect(workspace.selectedPluginTarget).toBeNull();
    expect(container.querySelector<HTMLInputElement>('input[type="search"]')?.value).toBe("provider");
    expect(container.querySelector(".plugins-shell")?.getAttribute("data-compact-detail-open")).toBe("false");
    await act(async () => root.unmount());
  });

  it("activates the exact package version at the Instance boundary", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));
    const activate = container.querySelector<HTMLInputElement>(
      'input[value="1.0.0"]',
    );
    await act(async () => activate?.click());

    expect(mockActivatePlugin).toHaveBeenCalledWith(
      "builtin-tool",
      "1.0.0",
      expect.objectContaining({
        headers: expect.objectContaining({ "Idempotency-Key": expect.any(String) }),
      }),
      expect.any(Function),
    );

    await act(async () => root.unmount());
  });

  it("renders a refused removal as prose rather than backend text", async () => {
    mockUsePluginCatalogQuery.mockReturnValue(query({
      ...catalog(),
      packages: [{
        name: "shared-provider",
        latest_version: "2.0.0",
        versions: [
          {
            version: "2.0.0",
            description: "Shared provider",
            display_description: "Shared provider",
            artifact_location: "catalog",
            components: [],
            removable: false,
            content_digest: "b".repeat(64),
            surfaces: ["provider"],
          },
          {
            version: "1.0.0",
            description: "Shared provider",
            display_description: "Shared provider",
            artifact_location: "catalog",
            components: [],
            removable: true,
            content_digest: "c".repeat(64),
            surfaces: ["provider"],
          },
        ],
      }],
    }));
    mockRemovePlugin.mockResolvedValue({
      name: "shared-provider",
      version: "2.0.0",
      refusal: {
        kind: "bound",
        references: [{ context_id: "context-123", scope: "context" }],
      },
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));

    const remove = container.querySelector<HTMLButtonElement>(
      '[aria-label="Delete shared-provider version 1.0.0"]',
    );
    await act(async () => remove?.click());

    const confirm = [...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')]
      .find((button) => button.textContent === "Delete version");
    await act(async () => confirm?.click());

    const alert = container.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain("Still in use by work context-123");
    expect(alert?.textContent).not.toContain("instance.plugins.remove");

    await act(async () => root.unmount());
  });

  it("clears a search that matches no installed package", async () => {
    const container = document.createElement("div"), root = createRoot(container);
    document.body.append(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));
    const search = container.querySelector<HTMLInputElement>('input[type="search"]');
    if (search === null) throw new Error("Missing plugin search");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(search, "no-package-matches");
      search.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const empty = container.querySelector(".plugin-catalog-pane .surface-empty-state");
    expect(empty?.querySelector("strong")?.textContent).toBe(t("plugins.catalog.empty"));
    const action = empty?.querySelector<HTMLButtonElement>("button");
    expect(action?.textContent).toBe(t("plugins.catalog.clearFilters"));
    await act(async () => action?.click());
    expect(container.querySelectorAll(".plugin-catalog-row").length).toBeGreaterThan(0);
    expect(search.value).toBe("");
    await act(async () => root.unmount());
  });

  it("offers retry when the catalog cannot be read", async () => {
    const refetch = vi.fn();
    mockUsePluginCatalogQuery.mockReturnValue({ data: undefined, isLoading: false, error: new Error("Catalog unavailable"), refetch });
    const container = document.createElement("div"), root = createRoot(container);
    document.body.append(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));
    expect(container.querySelectorAll(".surface-empty-state")).toHaveLength(0);
    expect(container.querySelector('[role="alert"]')).not.toBeNull();
    const retry = [...container.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === t("plugins.catalog.retry"));
    await act(async () => retry?.click());
    expect(refetch).toHaveBeenCalledOnce();
    await act(async () => root.unmount());
  });

  it("offers import when the instance catalog is empty", async () => {
    mockUsePluginCatalogQuery.mockReturnValue(query({ ...catalog(), packages: [], bindings: { instance: [] } }));
    const container = document.createElement("div"), root = createRoot(container);
    document.body.append(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));
    const empty = container.querySelector(".plugin-catalog-pane .surface-empty-state");
    expect(empty?.querySelector("strong")?.textContent).toBe(t("plugins.catalog.noneInstalled"));
    const action = empty?.querySelector<HTMLButtonElement>("button");
    expect(action?.textContent).toBe(t("plugins.catalog.import"));
    await act(async () => action?.click());
    expect(document.querySelector('[role="dialog"]')).not.toBeNull();
    await act(async () => root.unmount());
  });

  it("shows the shared loading state while Catalog data is unavailable", async () => {
    mockUsePluginCatalogQuery.mockReturnValue({
      data: undefined,
      error: null,
      isLoading: true,
      refetch: vi.fn(),
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<InstancePluginSettingsSurface />));
    expect(container.querySelector('[role="status"].loading-indicator')).not.toBeNull();
    await act(async () => root.unmount());
  });
});

function visibleRowNames(container: HTMLElement): string[] {
  return [...container.querySelectorAll<HTMLElement>(".plugin-catalog-row[data-plugin-name]")].map(
    (row) => row.dataset.pluginName ?? "",
  );
}
