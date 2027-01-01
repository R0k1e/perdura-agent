// @vitest-environment jsdom

import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  LocalizedSettingsSurface as DashboardSettingsSurfaceView,
} from "./settingsPresentation";
import {
  BackendSettingsRouteView,
  SettingsDocumentSurface,
} from "./SettingsRouteView";

const testApi = { fetch: vi.fn<typeof fetch>(), rootUrl: () => "", url: (path: string) => path };

const mockUseWorkspaceStore = vi.fn();
const mockReadScopedSettings = vi.fn();
const mockReadBackendSection = vi.fn();
vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { fetch: vi.fn(), rootUrl: () => "", url: (path: string) => path },
    clientFor: () => ({
      fetch: vi.fn(),
      rootUrl: () => "",
      url: (path: string) => path,
    }),
    runtime: { mode: "web-browser" },
  }),
}));

vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({
    activeConnection: { id: "backend-a", label: "Backend A" },
  }),
}));

vi.mock("@/app/workspaceStore", () => ({
  useWorkspaceStore: (select: (state: { selectedSettingsSection: string | null }) => unknown) => select(mockUseWorkspaceStore()),
}));

vi.mock("@/app/useWorkspaceNavigation", () => ({
  useWorkspaceNavigation: () => ({
    snapshotFromWorkspace: () => ({}),
    commitWorkspaceSnapshot: (snapshot: { settingsSection: string | null }) => mockUseWorkspaceStore().setSelectedSettingsSection(snapshot.settingsSection),
  }),
}));

vi.mock("@/shell/CenterSurfaceLayout", () => ({
  CenterSurfaceLayout: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

vi.mock("./GeneralSettingsSection", () => ({
  GeneralSettingsSection: ({
    surface,
  }: {
    surface: DashboardSettingsSurfaceView;
  }) => (
    <div>
      GeneralSettingsSection
      {surface.groups.map((group) => (
        <details key={group.id}><summary>{group.title}</summary><div id={`settings-group-${group.id}`} tabIndex={-1}>
          {group.title}
          {(group.field_keys ?? []).map((fieldKey) => (
            <span id={`settings-field-${fieldKey}`} key={fieldKey} tabIndex={-1}>
              {fieldKey}
            </span>
          ))}
        </div></details>
      ))}
    </div>
  ),
}));

vi.mock("@/domains/observability/ObservabilityRouteView", () => ({ ObservabilityRouteView: () => <div>Native diagnostic evidence</div> }));

vi.mock("./ModelsSection", () => ({
  ModelsSection: () => <div>ModelsSection</div>,
}));

vi.mock("./SecretsSection", () => ({
  SecretsSection: () => <div>SecretsSection</div>,
}));

vi.mock("./ScopedSettingsSection", () => ({
  ScopedSettingsSection: ({
    anchorId,
    fieldKeys,
  }: {
    anchorId: string;
    fieldKeys: readonly string[];
  }) => (
    <div id={anchorId} tabIndex={-1}>
      ScopedSettingsSection
      {fieldKeys.map((fieldKey) => (
        <span id={`settings-field-${fieldKey}`} key={fieldKey} tabIndex={-1}>
          {fieldKey}
        </span>
      ))}
    </div>
  ),
}));

vi.mock("@/domains/plugins/InstancePluginSettingsSurface", () => ({ InstancePluginSettingsSurface: () => <div>Instance plugin catalog</div> }));
vi.mock("@/domains/plugins/ContextPluginSettingsRoute", () => ({ ContextPluginSettingsRoute: ({ target }: { target: { contextId: string; inferenceId: string | null } }) => <div>Work plugin bindings {target.contextId} {target.inferenceId}</div> }));

vi.mock("@/generated/ui/client", () => ({
  patchInstanceScopedSettingsEndpointUiApiV1SettingsInstancePatch: vi.fn(),
  patchContextScopedSettingsEndpointUiApiV1ContextsContextIdSettingsPatch: vi.fn(),
  readInstanceScopedSettingsEndpointUiApiV1SettingsInstanceGet: () => mockReadScopedSettings({ scope: "instance" }),
  readContextScopedSettingsEndpointUiApiV1ContextsContextIdSettingsGet: (contextId: string) => mockReadScopedSettings({ scope: "context", contextId, inferenceId: null }),
  readRunScopedSettingsEndpointUiApiV1ContextsContextIdRunsRunIdSettingsGet: (contextId: string, inferenceId: string) => mockReadScopedSettings({ scope: "context", contextId, inferenceId }),
  readBackendSectionEndpointUiApiV1BackendSectionGet: (...args: unknown[]) =>
    mockReadBackendSection(...args),
}));

const INSTANCE_SURFACES: DashboardSettingsSurfaceView[] = [
  {
    id: "general",
    title: "General",
    groups: [
      {
        id: "setup-entry",
        title: "Setup",
        kind: "setup-entry",
        field_keys: [],
      },
      {
        id: "product-updates",
        title: "Update",
        kind: "product-updates",
        field_keys: [],
      },
      {
        id: "connections",
        title: "Connection",
        kind: "connections",
        field_keys: [],
      },
      {
        id: "profile",
        title: "Profile",
        kind: "scoped-fields",
        field_keys: ["profile.user_timezone"],
      },
      {
        id: "system-paths",
        title: "Paths",
        kind: "system-paths",
        field_keys: ["system.config_path"],
      },
    ],
  },
  {
    id: "permissions",
    title: "Permissions",
    groups: [{
      id: "policy",
      title: "Permissions",
      kind: "scoped-fields",
      field_keys: ["execution.sandbox", "execution.approval", "execution.network", "execution.always_allow"],
    }],
  },
  {
    id: "execution",
    title: "Execution",
    groups: [{
      id: "inference",
      title: "Inference",
      kind: "scoped-fields",
      field_keys: ["execution.seed"],
    }],
  },
  {
    id: "models",
    title: "Models",
    groups: [
      { id: "default-model", title: "Default model", kind: "default-model", field_keys: ["models.default_model_id"] },
      { id: "model-registry", title: "Model registry", kind: "model-registry", field_keys: ["models.models"] },
    ],
  },
  {
    id: "secrets",
    title: "Secrets",
    groups: [
      { id: "add-secret", title: "Add secret", kind: "add-secret", field_keys: [] },
      { id: "stored-secrets", title: "Stored secrets", kind: "stored-secrets", field_keys: ["secrets.locators"] },
    ],
  },
];

const OWNER_SURFACES: DashboardSettingsSurfaceView[] = [
  {
    id: "general",
    title: "General",
    groups: [{
      id: "profile",
      title: "Profile",
      kind: "scoped-fields",
      field_keys: ["profile.user_timezone"],
    }],
  },
  {
    id: "models",
    title: "Models",
    groups: [
      { id: "default-model", title: "Default model", kind: "default-model", field_keys: ["models.default_model_id"] },
    ],
  },
  {
    id: "secrets",
    title: "Secrets",
    groups: [
      { id: "add-secret", title: "Add secret", kind: "add-secret", field_keys: [] },
      { id: "stored-secrets", title: "Stored secrets", kind: "stored-secrets", field_keys: ["secrets.locators"] },
    ],
  },
];

function scopedSettingsDocument(
  surfaces: DashboardSettingsSurfaceView[] = INSTANCE_SURFACES,
  scope: "instance" | "context" = "instance",
) {
  return {
    scope,
    context_id: scope === "instance" ? null : "context-123",
    inference_id: null, revision: scope === "context" ? 7 : null, lineage: [], read_only: false,
    surfaces,
    fields: [
      {
        key: "profile.user_timezone",
        section: "profile",
        title: "User timezone",
        description: "Private descriptive copy",
        control_kind: "timezone",
        editable: true,
        secret: false,
        supported_scopes: ["instance", "context"],
        local_value: null,
        effective_value: "Asia/Shanghai",
        inherited_from: "instance",
      },
      {
        key: "system.config_path",
        section: "system",
        title: "Config path",
        description: "Redundant path explanation",
        control_kind: "path",
        editable: false,
        secret: false,
        supported_scopes: ["instance"],
        local_value: null,
        effective_value: "/tmp/config.yml",
        inherited_from: "instance",
      },
      {
        key: "execution.seed",
        section: "execution",
        title: "Random seed",
        description: "Seed",
        control_kind: "number",
        editable: true,
        secret: false,
        supported_scopes: ["instance", "context"],
        local_value: 1,
        effective_value: 1,
        inherited_from: "instance",
      },
    ],
  };
}

function navTabLabels(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll('[role="tab"]')).map(
    (tab) => tab.textContent ?? "",
  );
}

async function renderWithQueryClient(node: ReactNode, container: HTMLDivElement) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const root = createRoot(container);
  await act(async () => {
    root.render(<QueryClientProvider client={queryClient}>{node}</QueryClientProvider>);
  });
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  return root;
}

function setSearchValue(input: HTMLInputElement, value: string) {
  const setInputValue = Object.getOwnPropertyDescriptor(
    HTMLInputElement.prototype,
    "value",
  )?.set;
  setInputValue?.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

describe("SettingsRouteView catalog navigation", () => {
  const setSelectedSettingsSection = vi.fn();

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    HTMLElement.prototype.scrollIntoView = vi.fn();
    mockUseWorkspaceStore.mockReturnValue({
      selectedTarget: {
        connectionId: "backend-a",
        contextId: "context-123",
      },
      selectedSettingsSection: null,
      setSelectedSettingsSection,
    });
    mockReadScopedSettings.mockResolvedValue(scopedSettingsDocument());
    mockReadBackendSection.mockResolvedValue({
      surface_kind: "web-browser",
      access: {},
      diagnostics: { messages: [] },
      account_usage: null,
    });
  });

  afterEach(() => {
    document.body.innerHTML = "";
    vi.clearAllMocks();
  });

  it("uses the backend-declared Instance surfaces and converges old selections to General", async () => {
    mockUseWorkspaceStore.mockReturnValue({
      selectedTarget: { connectionId: "backend-a", contextId: "context-123" },
      selectedSettingsSection: "backend",
      setSelectedSettingsSection,
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(<BackendSettingsRouteView />, container);

    expect(navTabLabels(container)).toEqual([
      "General",
      "Permissions",
      "Execution",
      "Models",
      "Secrets",
      "Plugins",
      "Runtime diagnostics",
    ]);
    expect(container.textContent).toContain("GeneralSettingsSection");
    expect(setSelectedSettingsSection).toHaveBeenCalledWith("general");
    const tabs = container.querySelector('[role="tablist"]');
    const panel = container.querySelector('[role="tabpanel"]');
    expect(tabs).not.toBeNull();
    expect(panel).not.toBeNull();
    const selectedTab = tabs?.querySelector('[aria-selected="true"]');
    expect(selectedTab?.getAttribute("aria-controls")).toBe(panel?.id);
    expect(panel?.getAttribute("aria-labelledby")).toBe(selectedTab?.id);

    await act(async () => root.unmount());
  });

  it("retains a native work plugins section with its exact owner", async () => {
    mockUseWorkspaceStore.mockReturnValue({ selectedSettingsSection: "plugins", setSelectedSettingsSection });
    const container = document.createElement("div"); document.body.appendChild(container);
    const root = await renderWithQueryClient(<SettingsDocumentSurface api={testApi} connectionId="remote" target={{ scope: "context", contextId: "owner", inferenceId: "frozen-run" }} />, container);
    expect(container.querySelector('[aria-selected="true"]')?.id).toBe("settings-tab-plugins");
    expect(container.textContent).toContain("Work plugin bindings owner frozen-run");
    expect(setSelectedSettingsSection).not.toHaveBeenCalled();
    await act(async () => root.unmount());
  });

  it("opens the Instance catalog in the Settings plugins section", async () => {
    mockUseWorkspaceStore.mockReturnValue({ selectedSettingsSection: "plugins", setSelectedSettingsSection });
    const container = document.createElement("div"); document.body.appendChild(container);
    const root = await renderWithQueryClient(<BackendSettingsRouteView />, container);
    expect(container.querySelector('[aria-selected="true"]')?.id).toBe("settings-tab-plugins");
    expect(container.textContent).toContain("Instance plugin catalog");
    expect(setSelectedSettingsSection).not.toHaveBeenCalled();
    await act(async () => root.unmount());
  });

  it("opens native diagnostics within Instance settings and keeps its selected navigation item", async () => {
    mockUseWorkspaceStore.mockReturnValue({ selectedSettingsSection: "diagnostics", setSelectedSettingsSection });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(<BackendSettingsRouteView />, container);
    expect(navTabLabels(container)).toContain("Runtime diagnostics");
    expect(container.querySelector('[aria-selected="true"]')?.textContent).toBe("Runtime diagnostics");
    expect(container.textContent).toContain("Native diagnostic evidence");
    await act(async () => root.unmount());
  });

  it("uses General with Profile, Models, and Secrets for owner settings", async () => {
    mockReadScopedSettings.mockResolvedValue(
      scopedSettingsDocument(OWNER_SURFACES, "context"),
    );
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(
      <SettingsDocumentSurface api={testApi} connectionId="backend-a" target={{ scope: "context", contextId: "context-123", inferenceId: null }} />,
      container,
    );

    expect(navTabLabels(container)).toEqual(["General", "Models", "Secrets", "Plugins"]);
    expect(container.textContent).toContain("ScopedSettingsSection");
    expect(mockReadBackendSection).not.toHaveBeenCalled();

    await act(async () => root.unmount());
  });

  it("gives context settings no permissions section", async () => {
    mockReadScopedSettings.mockResolvedValue(
      scopedSettingsDocument(OWNER_SURFACES, "context"),
    );
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(
      <SettingsDocumentSurface api={testApi} connectionId="backend-a" target={{ scope: "context", contextId: "context-123", inferenceId: null }} />,
      container,
    );
    expect(navTabLabels(container)).toEqual(["General", "Models", "Secrets", "Plugins"]);
    expect(navTabLabels(container)).not.toContain("Permissions");
    await act(async () => root.unmount());
  });

  it("does not fetch the Instance scope for owner Models", async () => {
    mockUseWorkspaceStore.mockReturnValue({
      selectedTarget: { connectionId: "backend-a", contextId: "context-123" },
      selectedSettingsSection: "models",
      setSelectedSettingsSection,
    });
    mockReadScopedSettings.mockResolvedValue(
      scopedSettingsDocument(OWNER_SURFACES, "context"),
    );
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(
      <SettingsDocumentSurface api={testApi} connectionId="backend-a" target={{ scope: "context", contextId: "context-123", inferenceId: null }} />,
      container,
    );

    expect(mockReadScopedSettings).toHaveBeenCalledWith({
      scope: "context",
      contextId: "context-123",
      inferenceId: null,
    });
    expect(mockReadScopedSettings).not.toHaveBeenCalledWith({ scope: "instance" });
    expect(container.textContent).toContain("ModelsSection");

    await act(async () => root.unmount());
  });

  it("searches a config field and focuses its rendered anchor", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(<BackendSettingsRouteView />, container);
    const searchInput = container.querySelector(
      "#settings-nav-search",
    ) as HTMLInputElement;

    await act(async () => setSearchValue(searchInput, "config path"));
    const result = Array.from(
      container.querySelectorAll<HTMLButtonElement>('[role="option"]'),
    ).find((button) => button.textContent?.includes("Config path"));
    expect(result).toBeDefined();

    await act(async () => result?.click());

    expect(setSelectedSettingsSection).toHaveBeenCalledWith("general");
    expect(document.activeElement?.id).toBe("settings-field-system.config_path");
    expect(document.activeElement?.closest("details")?.open).toBe(true);
    expect(HTMLElement.prototype.scrollIntoView).toHaveBeenCalled();

    await act(async () => root.unmount());
  });

  it("exposes the catalog directly and supports keyboard category selection", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(<BackendSettingsRouteView />, container);
    expect(container.querySelector("h1")?.textContent).toBe("General");
    const generalTab = container.querySelector<HTMLButtonElement>("#settings-tab-general");
    generalTab?.focus();
    await act(async () => generalTab?.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })));
    expect(document.activeElement?.id).toBe("settings-tab-permissions");
    expect(setSelectedSettingsSection).toHaveBeenCalledWith("permissions");
    await act(async () => root.unmount());
  });

  it("finds a group through the same search and focuses its rendered anchor", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(<BackendSettingsRouteView />, container);
    const input = container.querySelector<HTMLInputElement>("#settings-nav-search")!;
    await act(async () => setSearchValue(input, "Connection"));
    const result = Array.from(container.querySelectorAll<HTMLButtonElement>('[role="option"]')).find((button) => button.querySelector("strong")?.textContent === "Connection");
    expect(result).toBeDefined();
    await act(async () => result?.click());
    expect(document.activeElement?.id).toBe("settings-group-connections");
    expect(HTMLElement.prototype.scrollIntoView).toHaveBeenCalled();
    await act(async () => root.unmount());
  });

  it("reports an empty search result without restoring frontend fallback tabs", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(<BackendSettingsRouteView />, container);
    const searchInput = container.querySelector(
      "#settings-nav-search",
    ) as HTMLInputElement;

    await act(async () => setSearchValue(searchInput, "missing"));

    expect(container.textContent).toContain("No matching sections");
    expect(navTabLabels(container)).toEqual([]);

    await act(async () => root.unmount());
  });

  it("keeps diagnostics reachable when the settings catalog is unavailable", async () => {
    mockReadScopedSettings.mockRejectedValue(new Error("503 settings boom"));
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderWithQueryClient(<BackendSettingsRouteView />, container);

    expect(container.textContent).toContain("This scope has no settings to show yet");
    expect(container.textContent).not.toContain("503 settings boom");
    expect(navTabLabels(container)).toEqual(["Plugins", "Runtime diagnostics"]);

    await act(async () => root.unmount());
  });
});
