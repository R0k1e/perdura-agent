// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PluginConfigurationSection } from "./PluginConfigurationSection";
import { PluginDetailPane } from "./PluginDetailPane";

const mocks = vi.hoisted(() => ({
  configurationData: vi.fn(),
  portsEnabled: vi.fn<(enabled: boolean) => void>(),
  writePluginConfig: vi.fn(),
  writeContextConfig: vi.fn(),
}));

vi.mock("@tanstack/react-query", () => ({
  useMutation: () => ({ error: null, isPending: false, mutate: vi.fn() }),
  useQueryClient: () => ({ invalidateQueries: vi.fn(), setQueryData: vi.fn() }),
  useQuery: ({ queryKey }: { queryKey: readonly unknown[] }) => queryKey[1] === "im-presence" ? { data: [], error: null, isError: false } : ({ data: { context_id: "child-context", inference_id: null, revision: 7, lineage: [], config: mocks.configurationData() }, isPending: false, error: null, refetch: vi.fn() }),
}));

// The capabilities region reaches the one frame component for its UI preview,
// which reads the app's API client. This file asserts the header and the
// configuration region, so the client is stubbed rather than provided.
vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: {
      fetch: globalThis.fetch,
      rootUrl: () => "http://backend.invalid",
      url: (path: string) => `http://backend.invalid${path}`,
    },
  }),
}));

vi.mock("@/generated/ui/client", () => ({
  readImPresenceUiApiV1PluginsImPresenceGet: async () => [],
  getExportPluginPackageUiApiV1PluginsNameVersionPackageGetUrl:
    (name: string, version: string) => `/ui-api/v1/plugins/${name}/${version}/package`,
  getPluginImContractUiApiV1PluginsNameImContractGet: async () => ({
    attachment_supported: false,
    display_name: "Feishu",
    fields: [{
      helper: "",
      key: "app_id",
      label: "App ID",
      required: true,
      secret: false,
      source_url: "",
      validation_hint: "",
    }],
    inbound_supported: true,
    ingress_mechanisms: [],
    known_limitations: [],
    outbound_supported: true,
    platform: "feishu",
    reply_addressable: true,
    setup_mode: "fields",
    setup_steps: [],
    startup_supported: true,
  }),
  dashboardContextPluginConfig: vi.fn(),
  dashboardPatchContextPluginConfig: (...args: unknown[]) => mocks.writeContextConfig(...args),
  writePluginConfigUiApiV1PluginsNameVersionConfigPost: (...args: unknown[]) => mocks.writePluginConfig(...args),
}));

vi.mock("./pluginRouteQueries", () => ({
  parsePluginConfigView: (value: unknown) => value,
  usePluginConfigurationQuery: () => ({
    data: mocks.configurationData(),
    error: null,
    isLoading: false,
    refetch: vi.fn(),
  }),
  // The per-surface detail aggregate is a separate concern from this file's
  // header/facts/config assertions, so it stays in its own not-loaded state here
  // rather than fetching real detail data.
  usePluginDetailQuery: () => ({
    data: undefined,
    isError: true,
    isLoading: false,
  }),
  usePluginDependencyQuery: () => ({ data: undefined }),
  usePluginAssetQuery: () => ({
    data: undefined,
    isError: false,
    isLoading: false,
  }),
  usePluginPortsQuery: (
    _connectionId: string,
    _name: string,
    enabled: boolean,
  ) => {
    mocks.portsEnabled(enabled);
    return { data: undefined, isError: false, isLoading: false };
  },
}));

const routeApi = {
  fetch: globalThis.fetch,
  rootUrl: () => "",
  url: (path: string) => path,
};

const CONTEXT_TARGET = { connectionId: "backend-a", contextId: "child-context", inferenceId: null };
const SCOPES = [undefined, CONTEXT_TARGET] as const;

describe("Plugin detail data sections", () => {
  beforeEach(() => {
    mocks.configurationData.mockReturnValue(genericConfigurationView());
  });

  afterEach(() => {
    document.body.innerHTML = "";
    vi.clearAllMocks();
  });

  it("states why a refused package cannot be used and offers only its removal", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const onDeleteVersion = vi.fn(async () => undefined);
    const detailFetch = vi.fn(async () => new Response("{}"));
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => root.render(
      <PluginDetailPane
        bindings={{ instance: [] }}
        busyKey={null}
        connectionId="backend-a"
        family={{
          latest_version: "0.1.0",
          name: "tally-board",
          versions: [{
            content_digest: "a".repeat(64),
            description: "A small tally board",
            display_description: "A small tally board",
            artifact_location: "catalog",
            components: [],
            removable: true, core: false,
            surfaces: [],
            version: "0.1.0",
            refusal: "extensions.dev.perdura.ui.mount_point: Extra inputs are not permitted",
          }],
        }}
        onActivate={vi.fn(async () => undefined)}
        onBack={vi.fn()}
        onDeactivate={vi.fn(async () => undefined)}
        onDeleteVersion={onDeleteVersion}
        onDeletePackage={vi.fn(async () => undefined)}
        routeApi={{ fetch: detailFetch, rootUrl: () => "", url: (path: string) => path }}
      />,
    ));

    const refused = container.querySelector(".plugin-refused");
    expect(refused?.querySelector("code")?.textContent).toContain("mount_point");
    // Nothing of a refused package is loaded, configured or exported.
    expect(container.querySelector(".plugin-package-details")).toBeNull();
    expect(detailFetch).not.toHaveBeenCalled();

    await act(async () => refused?.querySelector<HTMLButtonElement>(".plugin-package-delete")?.click());
    const confirm = document.querySelector<HTMLButtonElement>(".btn--danger");
    await act(async () => confirm?.click());
    expect(onDeleteVersion).toHaveBeenCalledWith("0.1.0");

    await act(async () => root.unmount());
  });

  it("asks the backend for no ports when the package declares no port surface", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const detailFetch = vi.fn(async () => new Response("{}"));
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => root.render(
      <PluginDetailPane
        bindings={{ instance: [] }}
        busyKey={null}
        connectionId="backend-a"
        family={{
          latest_version: "2.0.0",
          name: "browser",
          versions: [{
            content_digest: "a".repeat(64),
            description: "Browser automation",
            display_description: "Browser automation",
            artifact_location: "catalog",
            components: [],
            removable: true, core: false,
            surfaces: ["tool"],
            version: "2.0.0",
          }],
        }}
        onActivate={vi.fn(async () => undefined)}
        onBack={vi.fn()}
        onDeactivate={vi.fn(async () => undefined)}
        onDeleteVersion={vi.fn(async () => undefined)}
        onDeletePackage={vi.fn(async () => undefined)}
        routeApi={{ fetch: detailFetch, rootUrl: () => "", url: (path: string) => path }}
      />,
    ));

    // A port is a contract an operator now reads — but only for a package that
    // declares one. This package declares the tool surface alone, so the ports
    // endpoint is not asked, and no port section renders.
    expect(mocks.portsEnabled).toHaveBeenCalledWith(false);
    expect(container.querySelector("#plugin-surface-port")).toBeNull();
    expect(
      detailFetch.mock.calls.flat().map(String).filter((url) => url.includes("/ports")),
    ).toEqual([]);

    await act(async () => root.unmount());
  });

  it("links every surface named in the header fact line to its own section", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => root.render(
      <PluginDetailPane
        bindings={{ instance: [] }}
        busyKey={null}
        connectionId="backend-a"
        family={{
          latest_version: "2.0.0",
          name: "browser",
          versions: [{
            content_digest: "a".repeat(64),
            description: "Browser automation",
            display_description: "Browser automation",
            artifact_location: "catalog",
            components: [],
            removable: true, core: false,
            // Deliberately out of enum order: the header reads them back in it.
            surfaces: ["config", "tool", "ui"],
            version: "2.0.0",
          }],
        }}
        onActivate={vi.fn(async () => undefined)}
        onBack={vi.fn()}
        onDeactivate={vi.fn(async () => undefined)}
        onDeleteVersion={vi.fn(async () => undefined)}
        onDeletePackage={vi.fn(async () => undefined)}
        routeApi={routeApi}
      />,
    ));

    const surfaceLinks = [
      ...container.querySelectorAll<HTMLAnchorElement>(".plugin-detail-surfaces a"),
    ];
    expect(surfaceLinks.map((link) => link.textContent)).toEqual([
      "Tools",
      "UI",
      "Configuration fields",
    ]);
    // A configuration surface has no section of its own; its link lands on the
    // region that actually renders it, which is where the reader was going.
    expect(surfaceLinks.map((link) => link.getAttribute("href"))).toEqual([
      "#plugin-surface-tool",
      "#plugin-surface-ui",
      "#plugin-owner-settings-heading",
    ]);

    await act(async () => root.unmount());
  });

  it("heads the detail with the plugin itself, not a decorative label", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => root.render(
      <PluginDetailPane
        bindings={{ instance: [] }}
        busyKey={null}
        connectionId="backend-a"
        family={{
          latest_version: "2.0.0",
          name: "browser",
          versions: [{
            content_digest: "a".repeat(64),
            description: "Browser automation",
            display_description: "Browser automation",
            artifact_location: "catalog",
            components: [],
            removable: true, core: false,
            surfaces: ["tool"],
            version: "2.0.0",
          }],
        }}
        onActivate={vi.fn(async () => undefined)}
        onBack={vi.fn()}
        onDeactivate={vi.fn(async () => undefined)}
        onDeleteVersion={vi.fn(async () => undefined)}
        onDeletePackage={vi.fn(async () => undefined)}
        routeApi={routeApi}
      />,
    ));

    const header = container.querySelector("header");
    // The pane is only ever reached by selecting a plugin, so a label repeating
    // that it is a plugin detail tells the reader what they already did.
    expect(header?.querySelector(".plugin-detail-kicker")).toBeNull();
    expect(header?.textContent).not.toContain("Plugin detail");
    // What the header does carry survives untouched.
    expect(container.querySelector("#plugin-detail-heading")?.textContent).toBe("browser");
    expect(header?.textContent).toContain("Browser automation");
    // The package's identity the list rows no longer carry is one fact line
    // under the name: id, version, source and type.
    expect([...(header?.querySelectorAll(".plugin-detail-facts > span") ?? [])].map((fact) => fact.textContent)).toEqual([
      "browser",
      "v2.0.0",
      "Imported",
      "Tools",
    ]);
    const packageDetails = container.querySelector<HTMLDetailsElement>(".plugin-package-details");
    expect(packageDetails?.open).toBe(false);
    expect(packageDetails?.textContent).toContain("Export");
    expect(container.querySelector<HTMLDetailsElement>(".plugin-version-details")?.open).toBe(false);
    const regions = [...container.querySelectorAll("article > section")];
    expect(regions.map((region) => region.getAttribute("aria-labelledby")).slice(0, 2)).toEqual(["plugin-owner-settings-heading", "plugin-bindings-heading"]);
    expect(header?.textContent).not.toContain(["Export", "package"].join(" "));

    await act(async () => root.unmount());
  });

  it("keeps an enabled binding presentation stable as lazy loading completes", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    const render = (loadState: "loaded" | "not_loaded") => <PluginDetailPane
        bindings={{
          instance: [{
            config_state: "not_required",
            content_digest: "a".repeat(64),
            enabled_surfaces: ["tool"],
            load_state: loadState,
            name: "browser",
            version: "2.0.0",
          }],
        }}
        busyKey={null}
        connectionId="backend-a"
        family={{
          latest_version: "2.0.0",
          name: "browser",
          versions: [{
            content_digest: "a".repeat(64),
            description: "Browser automation",
            display_description: "Browser automation",
            artifact_location: "catalog",
            components: [],
            removable: true, core: false,
            surfaces: ["tool"],
            version: "2.0.0",
          }],
        }}
        onActivate={vi.fn(async () => undefined)}
        onBack={vi.fn()}
        onDeactivate={vi.fn(async () => undefined)}
        onDeleteVersion={vi.fn(async () => undefined)}
        onDeletePackage={vi.fn(async () => undefined)}
        routeApi={routeApi}
      />;
    await act(async () => root.render(render("not_loaded")));

    const facts = container.querySelector(".plugin-effective-state")?.textContent ?? "";
    expect(facts).not.toBe("");
    expect(container.querySelector<HTMLInputElement>('input[type="radio"]:checked')?.value).toBe("2.0.0");
    await act(async () => root.render(render("loaded")));
    expect(container.querySelector(".plugin-effective-state")?.textContent).toBe(facts);
    expect(container.querySelector<HTMLInputElement>('input[type="radio"]:checked')?.value).toBe("2.0.0");

    await act(async () => root.unmount());
  });

  it("offers no save control for a scope with no configurable fields", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.configurationData.mockReturnValue({
      ...genericConfigurationView(),
      local_values: {},
      owner_id: "parent-context",
      owner_kind: "context",
      required: [],
      values: {},
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => root.render(
      <PluginConfigurationSection
        connectionId="backend-a"
        name="browser"
        version="1.0.0"
        target={CONTEXT_TARGET}
        routeApi={routeApi}
      />,
    ));

    expect(container.textContent).toContain("This plugin declares no configuration fields.");
    // Nothing to override, so there is no Edit control either — a disabled
    // control still advertises an action that does not exist.
    expect(container.querySelectorAll("button")).toHaveLength(0);
    expect(container.querySelectorAll('button[type="submit"]')).toHaveLength(0);
    expect(container.textContent).not.toContain("Save configuration");

    await act(async () => root.unmount());
  });

  it("renders an unbound exact package Config as read-only schema", async () => {
    mocks.configurationData.mockReturnValue({
      ...genericConfigurationView(),
      read_only: true,
      values: {},
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => root.render(
      <PluginConfigurationSection
        connectionId="backend-a"
        name="browser"
        version="1.0.0"
        routeApi={routeApi}
      />,
    ));

    expect(container.querySelector('button[type="submit"]')).toBeNull();
    expect(container.querySelector("input")).toBeNull();
    expect(container.textContent).toContain("Endpoint");
    expect(container.textContent).toContain("—");

    await act(async () => root.unmount());
  });

  it("keeps the edited draft and reports plugin, scope, and reason when save fails", async () => {
    mocks.writePluginConfig.mockRejectedValueOnce(new Error("backend rejected update"));
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginConfigurationSection
        connectionId="backend-a"
        name="browser"
        version="1.0.0"
        routeApi={routeApi}
      />,
    ));
    const endpoint = container.querySelector<HTMLInputElement>('input[type="text"]');
    if (endpoint === null) {
      throw new Error("Endpoint input was not rendered");
    }
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        "value",
      )?.set;
      setter?.call(endpoint, "https://new.invalid");
      endpoint.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    const alert = container.querySelector('[role="alert"]')?.textContent ?? "";
    expect(alert).toContain(
      "The browser configuration at Instance scope could not be saved.",
    );
    expect(alert).toContain("backend rejected update");
    expect(endpoint.value).toBe("https://new.invalid");
    await act(async () => root.unmount());
  });

  // POSC-001. A package with a bespoke editor kind renders that editor at every
  // scope. There is no second form below instance scope, and therefore no
  // heading naming one.
  it("renders one component and one editor kind at Instance and Context scope", async () => {
    const rendered: string[] = [];
    for (const target of SCOPES) {
      mocks.configurationData.mockReturnValue(
        browserConfigurationView({
          owner_id: target?.contextId ?? "instance",
          owner_kind: target === undefined ? "instance" : "context",
        }),
      );
      const container = document.createElement("div");
      document.body.appendChild(container);
      const root = createRoot(container);
      await act(async () => root.render(
        <PluginConfigurationSection
          connectionId="backend-a"
          name="browser"
          version="1.0.0"
          target={target}
          routeApi={routeApi}
        />,
      ));

      rendered.push(
        container.querySelector("[data-plugin-config-editor]")
          ?.getAttribute("data-plugin-config-editor") ?? "none",
      );
      expect(container.textContent).toContain("Plugin configuration");
      // The generic text form the scoped shape used to fall back to would show
      // the package's raw parameter names instead of its own editor.
      expect(container.querySelector('input[name="params.headless"]')).toBeNull();
      await act(async () => root.unmount());
      container.remove();
    }

    expect(rendered).toEqual(["browser", "browser"]);
  });

  // POSC-002. Origin is reported per field for a flat editor: what applies here,
  // that this scope did not set it, and which scope did.
  it("reports a Context field's effective value, absent local value and ancestor Context origin", async () => {
    mocks.configurationData.mockReturnValue({
      ...genericConfigurationView(),
      inherited_sources: [
        { entry_key: null, field_name: "endpoint", owner_kind: "context", context_origin: {context_id: "parent-context", revision: 3} },
      ],
      local_values: {},
      owner_id: "child-context",
      owner_kind: "context",
      values: { endpoint: "https://parent.invalid" },
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginConfigurationSection
        connectionId="backend-a"
        name="browser"
        version="1.0.0"
        target={CONTEXT_TARGET}
        routeApi={routeApi}
      />,
    ));

    const endpoint = container.querySelector<HTMLInputElement>('input[name="endpoint"]');
    // Absent locally: the box is empty and the effective value is what it would
    // hold if this scope set nothing.
    expect(endpoint?.value).toBe("");
    expect(endpoint?.placeholder).toBe("https://parent.invalid");
    expect(container.textContent).toContain("parent-context @ 3");
    // Requiredness is the package's declared requiredness, at every scope.
    expect(endpoint?.getAttribute("aria-required")).toBe("true");
    await act(async () => root.unmount());
  });

  // POSC-010. A bespoke editor reports origin per entry, addressed by the
  // identity its editor declared, not by a declared field name.
  it("reports a Context's own profile as its own and the ancestor Context profile as inherited", async () => {
    mocks.configurationData.mockReturnValue(contextIMConfigurationView());
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginConfigurationSection
        connectionId="backend-a"
        name="feishu"
        version="1.0.0"
        target={CONTEXT_TARGET}
        routeApi={routeApi}
      />,
    ));

    const entries = [...container.querySelectorAll<HTMLElement>("[data-config-entry]")];
    expect(entries.map((entry) => [
      entry.dataset.configEntry,
      entry.dataset.configEntryOrigin,
    ])).toEqual([
      ["backup", "local"],
      ["main", "context"],
    ]);
    expect(container.textContent).toContain("parent-context @ 3");
    await act(async () => root.unmount());
  });

  // POSC-011. Reading a scope's own payload and writing it back is a no-op: the
  // params are what was read, and no inherited entry becomes local.
  it("writes back exactly the payload this scope already held", async () => {
    mocks.configurationData.mockReturnValue(contextIMConfigurationView());
    mocks.writeContextConfig.mockResolvedValue({context_id: "child-context", inference_id: null, revision: 8, lineage: [], config: contextIMConfigurationView()});
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginConfigurationSection
        connectionId="backend-a"
        name="feishu"
        version="1.0.0"
        target={CONTEXT_TARGET}
        routeApi={routeApi}
      />,
    ));
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    expect(mocks.writeContextConfig).toHaveBeenCalledWith(
      "child-context",
      "feishu",
      {
        expected_revision: 7,
        values: {
          profiles: [
            { enabled: true, fields: { app_id: "backup-app" }, name: "backup", secret_refs: {} },
          ],
        },
        removals: [],
      },
      expect.objectContaining({
        headers: expect.objectContaining({ "Idempotency-Key": expect.any(String) }),
      }),
      routeApi.fetch,
    );
    await act(async () => root.unmount());
  });

  // POSC-003. Removing one inherited entry states that it does not apply here,
  // keyed by its identity. Its siblings stay inherited, which they cannot do if
  // the write restates them locally.
  it("removes one inherited entry without restating its siblings locally", async () => {
    mocks.configurationData.mockReturnValue(contextIMConfigurationView());
    mocks.writeContextConfig.mockResolvedValue({context_id: "child-context", inference_id: null, revision: 8, lineage: [], config: contextIMConfigurationView()});
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginConfigurationSection
        connectionId="backend-a"
        name="feishu"
        version="1.0.0"
        target={CONTEXT_TARGET}
        routeApi={routeApi}
      />,
    ));
    await act(async () => container
      .querySelector<HTMLButtonElement>('[aria-label="Do not apply main here"]')
      ?.click());
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    const request = mocks.writeContextConfig.mock.calls[0]?.[2] as {
      values: { profiles: { name: string }[] };
      removals: { entry_key: string; field_name: string }[];
    };
    expect(request.removals).toEqual([{ entry_key: "main", field_name: "profiles" }]);
    // The sibling the ancestor Context supplies is still inherited: restating it here would
    // pin it, and the boundary refuses a scope that both declares and removes.
    expect(request.values.profiles.map((profile) => profile.name)).toEqual(["backup"]);
    await act(async () => root.unmount());
  });

  // A removal is a statement, so it stays visible and reversible. A scope that
  // removed an entry reads differently from one that never inherited it.
  it("shows a removed inherited entry as removed here, and can apply it again", async () => {
    mocks.configurationData.mockReturnValue({
      ...contextIMConfigurationView(),
      removals: [{ entry_key: "main", field_name: "profiles" }],
      values: {
        profiles: [
          { enabled: true, fields: { app_id: "backup-app" }, name: "backup", secret_refs: {} },
        ],
      },
    });
    mocks.writeContextConfig.mockResolvedValue({context_id: "child-context", inference_id: null, revision: 8, lineage: [], config: contextIMConfigurationView()});
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginConfigurationSection
        connectionId="backend-a"
        name="feishu"
        version="1.0.0"
        target={CONTEXT_TARGET}
        routeApi={routeApi}
      />,
    ));

    expect(container.textContent).toContain("Removed at this scope");
    await act(async () => container
      .querySelector<HTMLButtonElement>('[aria-label="Apply main here again"]')
      ?.click());
    await act(async () => container.querySelector<HTMLButtonElement>('button[type="submit"]')?.click());

    expect(mocks.writeContextConfig.mock.calls[0]?.[2]).toMatchObject({ removals: [] });
    await act(async () => root.unmount());
  });

  it("places exact-version deletion in Backend and withholds family delete for a mixed family", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginDetailPane
        bindings={{
          instance: [{
            config_state: "ready",
            content_digest: "a".repeat(64),
            enabled_surfaces: ["tool"],
            load_state: "loaded",
            name: "browser",
            version: "2.0.0",
          }],
        }}
        busyKey={null}
        connectionId="backend-a"
        family={{
          latest_version: "2.0.0",
          name: "browser",
          versions: [
            {
              content_digest: "a".repeat(64),
              description: "Bound package",
              display_description: "Bound package",
              artifact_location: "catalog",
              components: [],
              removable: false, core: false,
              surfaces: ["tool"],
              version: "2.0.0",
            },
            {
              content_digest: "b".repeat(64),
              description: "Unused package",
              display_description: "Unused package",
              artifact_location: "catalog",
              components: [],
              removable: true, core: false,
              surfaces: ["tool"],
              version: "1.0.0",
            },
          ],
        }}
        onActivate={vi.fn(async () => undefined)}
        onBack={vi.fn()}
        onDeactivate={vi.fn(async () => undefined)}
        onDeleteVersion={vi.fn(async () => undefined)}
        onDeletePackage={vi.fn(async () => undefined)}
        routeApi={routeApi}
      />,
    ));

    const matrix = container.querySelector(".plugin-binding-matrix");
    // Exact deletion is now a per-version action in the Backend cell; there is no
    // separate removal section any more.
    expect(container.querySelector('[aria-labelledby="plugin-removal-heading"]')).toBeNull();
    // Only the version the backend reports as removable offers a delete control,
    // and it lives in that version's Backend cell.
    const removableRow = matrix?.querySelector('tr[data-version="1.0.0"]');
    expect(removableRow?.querySelector('[aria-label="Delete browser version 1.0.0"]')).not.toBeNull();
    expect(
      removableRow?.querySelector('td')?.querySelector(
        '[aria-label="Delete browser version 1.0.0"]',
      ),
    ).not.toBeNull();
    expect(
      removableRow?.querySelector("th")?.querySelector(
        '[aria-label="Delete browser version 1.0.0"]',
      ),
    ).toBeNull();
    const boundRow = matrix?.querySelector('tr[data-version="2.0.0"]');
    expect(boundRow?.querySelector('[aria-label="Delete browser version 2.0.0"]')).toBeNull();
    // Whole-package delete is atomic, so a mixed family (one version not removable)
    // offers no whole-family Delete entry at all.
    expect(
      container.querySelector('[aria-label="Delete every installed version of browser from the backend"]'),
    ).toBeNull();
    await act(async () => root.unmount());
  });

  it("keeps only Delete package for a removable single-version family", async () => {
    const onDeletePackage = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginDetailPane
        bindings={{ instance: [] }}
        busyKey={null}
        connectionId="backend-a"
        family={{
          latest_version: "0.1.0",
          name: "calculator",
          versions: [{
            content_digest: "a".repeat(64),
            description: "Calculator",
            display_description: "Calculator",
            artifact_location: "catalog",
            components: [],
            removable: true, core: false,
            surfaces: ["tool"],
            version: "0.1.0",
          }],
        }}
        onActivate={vi.fn(async () => undefined)}
        onBack={vi.fn()}
        onDeactivate={vi.fn(async () => undefined)}
        onDeleteVersion={vi.fn(async () => undefined)}
        onDeletePackage={onDeletePackage}
        routeApi={routeApi}
      />,
    ));

    expect(container.querySelector(
      '[aria-label="Delete every installed version of calculator from the backend"]',
    )).not.toBeNull();
    expect(container.querySelector(
      '[aria-label="Delete calculator version 0.1.0"]',
    )).toBeNull();

    await act(async () => root.unmount());
  });

  it("offers whole-package delete only when every version is removable, and confirms first", async () => {
    const onDeletePackage = vi.fn(async () => undefined);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginDetailPane
        bindings={{ instance: [] }}
        busyKey={null}
        connectionId="backend-a"
        family={{
          latest_version: "2.0.0",
          name: "browser",
          versions: [
            {
              content_digest: "a".repeat(64),
              description: "Latest",
              display_description: "Latest",
              artifact_location: "catalog",
              components: [],
              removable: true, core: false,
              surfaces: ["tool"],
              version: "2.0.0",
            },
            {
              content_digest: "b".repeat(64),
              description: "Previous",
              display_description: "Previous",
              artifact_location: "catalog",
              components: [],
              removable: true, core: false,
              surfaces: ["tool"],
              version: "1.0.0",
            },
          ],
        }}
        onActivate={vi.fn(async () => undefined)}
        onBack={vi.fn()}
        onDeactivate={vi.fn(async () => undefined)}
        onDeleteVersion={vi.fn(async () => undefined)}
        onDeletePackage={onDeletePackage}
        routeApi={routeApi}
      />,
    ));

    const deleteEntry = container.querySelector<HTMLButtonElement>(
      '[aria-label="Delete every installed version of browser from the backend"]',
    );
    expect(deleteEntry).not.toBeNull();

    await act(async () => deleteEntry?.click());
    // Destructive: nothing runs until the confirmation is accepted.
    expect(onDeletePackage).not.toHaveBeenCalled();
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog?.textContent).toContain("uninstalls every one of its versions");

    const confirm = [...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')]
      .find((button) => button.textContent === "Delete");
    await act(async () => confirm?.click());
    expect(onDeletePackage).toHaveBeenCalledTimes(1);

    await act(async () => root.unmount());
  });
});

describe("Plugin detail package export", () => {
  const clickedAnchors: HTMLAnchorElement[] = [];

  function captureAnchorClick(event: Event): void {
    const target = event.target;
    if (target instanceof HTMLAnchorElement) {
      clickedAnchors.push(target);
      event.preventDefault();
    }
  }

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    clickedAnchors.length = 0;
    URL.createObjectURL = vi.fn(() => "blob:plugin-package");
    URL.revokeObjectURL = vi.fn();
    document.addEventListener("click", captureAnchorClick, true);
  });

  afterEach(() => {
    document.removeEventListener("click", captureAnchorClick, true);
    document.body.innerHTML = "";
    vi.restoreAllMocks();
  });

  async function renderDetailPane(exportFetch: typeof globalThis.fetch) {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(
      <PluginDetailPane
        bindings={{ instance: [] }}
        busyKey={null}
        connectionId="backend-a"
        family={{
          latest_version: "2.0.0",
          name: "browser",
          versions: [
            {
              content_digest: "a".repeat(64),
              description: "Latest package",
              display_description: "Latest package",
              artifact_location: "catalog",
              components: [],
              removable: true, core: false,
              surfaces: ["tool"],
              version: "2.0.0",
            },
            {
              content_digest: "b".repeat(64),
              description: "Older package",
              display_description: "Older package",
              artifact_location: "catalog",
              components: [],
              removable: true, core: false,
              surfaces: ["tool"],
              version: "1.0.0",
            },
          ],
        }}
        onActivate={vi.fn(async () => undefined)}
        onBack={vi.fn()}
        onDeactivate={vi.fn(async () => undefined)}
        onDeleteVersion={vi.fn(async () => undefined)}
        onDeletePackage={vi.fn(async () => undefined)}
        routeApi={{ fetch: exportFetch, rootUrl: () => "", url: (path: string) => path }}
      />,
    ));
    const exportButton = [...container.querySelectorAll<HTMLButtonElement>(".plugin-package-details button")]
      .find((button) => button.textContent?.includes("Export"));
    if (exportButton === undefined) {
      throw new Error("The detail package details rendered no Export control");
    }
    return { container, exportButton, root };
  }

  it("downloads the displayed version exactly once", async () => {
    const exportFetch = vi.fn(async () => new Response("canonical-bytes", {
      headers: {
        "Content-Disposition": 'attachment; filename="browser-2.0.0.zip"',
        "Content-Type": "application/zip",
      },
    }));
    const { container, exportButton, root } = await renderDetailPane(exportFetch);

    await act(async () => exportButton.click());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(exportFetch).toHaveBeenCalledExactlyOnceWith(
      "/ui-api/v1/plugins/browser/2.0.0/package",
    );
    expect(clickedAnchors).toHaveLength(1);
    expect(clickedAnchors[0].download).toBe("browser-2.0.0.zip");
    expect(container.querySelector('.plugin-package-details [role="alert"]')).toBeNull();

    await act(async () => root.unmount());
  });

  it("reports an export failure instead of downloading nothing silently", async () => {
    const exportFetch = vi.fn(() => Promise.reject(new Error("404 Not Found")));
    const { container, exportButton, root } = await renderDetailPane(exportFetch);

    await act(async () => exportButton.click());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    expect(clickedAnchors).toHaveLength(0);
    expect(container.querySelector('.plugin-package-details [role="alert"]')?.textContent).toContain(
      "404 Not Found",
    );

    await act(async () => root.unmount());
  });
});

function genericConfigurationView() {
  return {
    config_state: "ready",
    editor_kind: "generic",
    inheritance_units: [],
    inherited_sources: [],
    local_values: { endpoint: "https://old.invalid" },
    name: "browser",
    optional: [],
    owner_id: "instance",
    owner_kind: "instance",
    read_only: false,
    removals: [],
    required: [{
      configured: true,
      default: "",
      description: "Service endpoint",
      examples: [],
      format: "string",
      label: "Endpoint",
      name: "endpoint",
      url: "",
    }],
    values: { endpoint: "https://old.invalid" },
    version: "1.0.0",
  };
}

function browserConfigurationView(overrides: Record<string, unknown>) {
  return {
    config_state: "ready",
    editor_kind: "browser",
    inheritance_units: [],
    inherited_sources: [],
    local_values: {},
    name: "browser",
    optional: [],
    read_only: false,
    removals: [],
    required: [],
    runtime_view: null,
    values: { backend: "playwright", headless: true },
    version: "1.0.0",
    ...overrides,
  };
}

/**
 * A Context holding its own `backup` connection while `main` reaches it from the
 * parent Context. Both are rendered; only `backup` is in the Context's own payload, and only
 * `main` carries a source record.
 */
function contextIMConfigurationView() {
  return {
    config_state: "ready",
    editor_kind: "im",
    inheritance_units: [{ field_name: "profiles", identity_key: "name" }],
    inherited_sources: [
      { entry_key: "main", field_name: "profiles", owner_kind: "context", context_origin: {context_id: "parent-context", revision: 3} },
    ],
    local_values: {
      profiles: [
        { enabled: true, fields: { app_id: "backup-app" }, name: "backup", secret_refs: {} },
      ],
    },
    name: "feishu",
    optional: [],
    owner_id: "child-context",
    owner_kind: "context",
    read_only: false,
    removals: [],
    required: [],
    runtime_view: { profiles: [] },
    values: {
      profiles: [
        { enabled: true, fields: { app_id: "backup-app" }, name: "backup", secret_refs: {} },
        { enabled: true, fields: { app_id: "main-app" }, name: "main", secret_refs: {} },
      ],
    },
    version: "1.0.0",
  };
}
