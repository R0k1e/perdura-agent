// @vitest-environment jsdom

// The owner settings surface for a frozen Run.
//
// All three owner surfaces are covered: General/Profile (scoped fields), Models (default model
// plus registry) and Secrets. Read-only means a summary — plain values — rather than a
// disabled form, because a disabled control reads worse than the value it holds and
// invites clicks that do nothing. Secrets report whether they are configured and never
// carry a value.
//
// Every "no control" assertion is paired with the same query against a live Context.

import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  LocalizedSettingsDocument as DashboardScopedSettingsDocumentView,
  LocalizedSettingsSurface,
} from "./settingsPresentation";
import { SettingsDocumentSurface } from "./SettingsRouteView";

const testApi = { fetch: vi.fn<typeof fetch>(), rootUrl: () => "", url: (path: string) => path };

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

// The timezone/model controls render through the shared `Select` primitive,
// which positions its popover through floating-ui (observes element size) and
// scrolls the active option into view on open — jsdom implements neither, so
// both are stubbed here the same way ScopedSettingsSection.test.tsx and
// PluginsRouteView.test.tsx stub them.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const patchInstanceSettings = vi.hoisted(() => vi.fn());
const patchContextSettings = vi.hoisted(() => vi.fn());
const deleteInstanceSecret = vi.hoisted(() => vi.fn());
const providerTest = vi.hoisted(() => vi.fn());

const selection = vi.hoisted(() => ({ settingsSection: "general" as string | null }));

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { fetch: vi.fn(), rootUrl: () => "", url: (path: string) => path },
    runtime: { mode: "web-browser" },
  }),
}));

vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({
    activeConnection: { id: "backend-a", label: "Backend A" },
  }),
}));

vi.mock("@/app/noticeStore", () => ({
  useNoticeStore: () => ({ pushNotice: vi.fn(), pushFailureNotice: vi.fn() }),
}));

vi.mock("@/app/workspaceStore", () => ({
  useWorkspaceStore: (select: (state: { selectedSettingsSection: string | null }) => unknown) => select({
    selectedSettingsSection: selection.settingsSection,
  }),
}));

vi.mock("@/app/useWorkspaceNavigation", () => ({
  useWorkspaceNavigation: () => ({
    snapshotFromWorkspace: () => ({}),
    commitWorkspaceSnapshot: (snapshot: { settingsSection: string | null }) => { selection.settingsSection = snapshot.settingsSection; },
  }),
}));

vi.mock("@/shell/DocumentCenterSurface", () => ({
  DocumentCenterSurface: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

vi.mock("@tanstack/react-query", () => ({
  // The Context permissions read only decides whether that section shows.
  useQuery: () => ({ data: undefined }),
  useMutation: (options?: {
    mutationFn?: (...args: unknown[]) => Promise<unknown>;
    onSuccess?: (value: unknown) => Promise<void> | void;
  }) => ({
    isPending: false,
    mutateAsync: async (...args: unknown[]) => {
      const result = await options?.mutationFn?.(...args);
      await options?.onSuccess?.(result);
      return result;
    },
  }),
  useQueryClient: () => ({
    getQueryData: () => currentDocument,
    cancelQueries: vi.fn().mockResolvedValue(undefined),
    invalidateQueries: vi.fn().mockResolvedValue(undefined),
    setQueryData: vi.fn(),
  }),
}));

vi.mock("@/infra/query/scopedSettingsDocumentQuery", () => ({
  scopedSettingsDocumentQueryKey: (...parts: unknown[]) => parts,
  useScopedSettingsDocumentQuery: () => ({
    data: currentDocument,
    error: null,
    isLoading: false,
    isFetching: false,
  }),
}));

vi.mock("@/infra/query/backendSectionQuery", () => ({
  useBackendSectionQuery: () => ({ data: undefined, error: null, isLoading: false }),
}));

vi.mock("@/generated/ui/client", () => ({
  patchInstanceScopedSettingsEndpointUiApiV1SettingsInstancePatch: (...args: unknown[]) =>
    patchInstanceSettings(...args),
  patchContextScopedSettingsEndpointUiApiV1ContextsContextIdSettingsPatch: (...args: unknown[]) => patchContextSettings(...args),
  decideInstanceSecretEndpointUiApiV1SettingsInstanceSecretsKeyPatch: (...args: unknown[]) =>
    deleteInstanceSecret(...args),
  setupProviderTestUiApiV1SetupProviderTestPost: (...args: unknown[]) =>
    providerTest(...args),
}));

const OWNER_SURFACES: LocalizedSettingsSurface[] = [
  {
    id: "general",
    title: "General",
    groups: [
      {
        id: "profile",
        title: "Profile",
        kind: "scoped-fields" as const,
        field_keys: ["profile.user_timezone"],
      },
    ],
  },
  {
    id: "models",
    title: "Models",
    groups: [
      {
        id: "default-model",
        title: "Default model",
        kind: "default-model" as const,
        field_keys: ["models.default_model_id"],
      },
    ],
  },
  {
    id: "secrets",
    title: "Secrets",
    groups: [
      { id: "add-secret", title: "Add secret", kind: "add-secret" as const },
      {
        id: "stored-secrets",
        title: "Stored secrets",
        kind: "stored-secrets" as const,
        field_keys: ["secrets.locators"],
      },
    ],
  },
];

const CONTEXT_DOCUMENT: DashboardScopedSettingsDocumentView = {
  scope: "context",
  context_id: "context-1",
  inference_id: null,
  revision: 7,
  lineage: [],
  read_only: false,
  surfaces: OWNER_SURFACES,
  fields: [
    {
      control_kind: "timezone",
      description: "Preferred timezone for user-facing timestamps.",
      editable: true,
      effective_value: "Europe/Berlin",
      inherited_from: "context",
      key: "profile.user_timezone",
      local_value: "Europe/Berlin",
      metadata: null,
      secret: false,
      section: "profile",
      supported_scopes: ["instance", "context"],
      title: "User timezone",
    },
    {
      control_kind: "model_id",
      description: "Default model selection for the current scope.",
      editable: true,
      effective_value: "gpt-review",
      inherited_from: "context",
      key: "models.default_model_id",
      local_value: "gpt-review",
      metadata: { available_model_ids: ["gpt-review"] },
      secret: false,
      section: "models",
      supported_scopes: ["instance", "context"],
      title: "Default model",
    },
    {
      control_kind: "secret_locators",
      description: "Configured secret locator list.",
      editable: false,
      effective_value: [
        { key: "PROVIDER_TOKEN", configured: true, source: "context" },
      ],
      inherited_from: "context",
      key: "secrets.locators",
      local_value: [{ key: "PROVIDER_TOKEN", configured: true, source: "context" }],
      metadata: null,
      secret: true,
      section: "secrets",
      supported_scopes: ["instance", "context"],
      title: "Secret locators",
    },
  ],
};

let currentDocument = CONTEXT_DOCUMENT;

type Mounted = { container: HTMLElement; root: Root };

async function mount(surfaceId: string, readOnly: boolean, inferenceId: string | null = readOnly ? "run-frozen" : null): Promise<Mounted> {
  selection.settingsSection = surfaceId;
  currentDocument = { ...CONTEXT_DOCUMENT, read_only: readOnly, inference_id: inferenceId };
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <SettingsDocumentSurface api={testApi} connectionId="backend-a" target={{ scope: "context", contextId: "context-1", inferenceId }} />,
    );
  });
  return { container, root };
}

async function unmount(mounted: Mounted): Promise<void> {
  await act(async () => mounted.root.unmount());
  mounted.container.remove();
}

function panelControls(container: HTMLElement): Element[] {
  return [
    ...container.querySelectorAll(
      // Native `<select>` is gone; the shared `Select` primitive renders its
      // trigger as a `button[aria-haspopup="listbox"]` instead, so that is the
      // form-control marker for a picker now.
      '#settings-tabpanel input, #settings-tabpanel button[aria-haspopup="listbox"], #settings-tabpanel textarea',
    ),
  ];
}

async function clickEverything(container: HTMLElement): Promise<void> {
  const controls = [
    ...container.querySelectorAll<HTMLElement>("#settings-tabpanel button"),
  ];
  for (const control of controls) {
    await act(async () => {
      control.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
  }
}

function allWriteMocks() {
  return [
    patchInstanceSettings,
    patchContextSettings,
    deleteInstanceSecret,
    providerTest,
  ];
}

describe("SettingsDocumentSurface for a frozen Run", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
    vi.clearAllMocks();
    patchContextSettings.mockImplementation(async () => currentDocument);
    patchInstanceSettings.mockImplementation(async () => currentDocument);
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("offers editable controls on every owner surface of a live Context", async () => {
    for (const surfaceId of ["general", "models", "secrets"]) {
      const mounted = await mount(surfaceId, false);
      if (surfaceId === "secrets") {
        // The add-secret form is collapsed behind an "Add secret" toggle
        // (SecretsSection.tsx); reveal it the way a user would before
        // checking for the editable controls it holds.
        const addToggle = mounted.container.querySelector<HTMLButtonElement>(
          "#settings-tabpanel button[aria-pressed]",
        );
        if (addToggle === null) {
          throw new Error("Writable secrets surface rendered no Add secret toggle.");
        }
        await act(async () => {
          addToggle.dispatchEvent(new MouseEvent("click", { bubbles: true }));
        });
      }
      const controls = panelControls(mounted.container);
      if (controls.length === 0) {
        throw new Error(
          `Writable ${surfaceId} surface rendered no form control; the read-only ` +
            "assertions below would then prove nothing.",
        );
      }
      await unmount(mounted);
    }
  });

  it("issues a settings patch from the writable General/Profile surface", async () => {
    const mounted = await mount("general", false);

    const trigger = mounted.container.querySelector(
      '#settings-tabpanel [aria-haspopup="listbox"]',
    );
    if (!(trigger instanceof HTMLButtonElement)) {
      throw new Error("Writable General/Profile surface rendered no timezone control.");
    }
    await act(async () => {
      trigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    // The timezone picker is searchable; its search input (and the options
    // it filters) render in a portal, outside `#settings-tabpanel`.
    const searchInput = document.querySelector<HTMLInputElement>('input[role="combobox"]');
    if (searchInput === null) {
      throw new Error("Writable timezone picker rendered no search input.");
    }
    await act(async () => {
      searchInput.focus();
      const setter = Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        "value",
      )?.set;
      setter?.call(searchInput, "shanghai");
      searchInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const shanghaiOption = document.querySelector<HTMLButtonElement>(
      '[role="option"][data-value="Asia/Shanghai"]',
    );
    if (shanghaiOption === null) {
      throw new Error(
        "Writable profile timezone picker rendered no Asia/Shanghai option.",
      );
    }
    await act(async () => {
      shanghaiOption.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      shanghaiOption.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    expect(patchContextSettings).toHaveBeenCalledWith(
      "context-1",
      { expected_revision: 7, patch: { profile: { user_timezone: "Asia/Shanghai" } } },
      expect.any(Object),
      testApi.fetch,
    );

    await unmount(mounted);
  });

  it("renders the General/Profile surface as plain values with no form control", async () => {
    const mounted = await mount("general", true);

    expect(mounted.container.textContent).toContain("User timezone");
    expect(mounted.container.textContent).toContain("Europe/Berlin");
    expect(panelControls(mounted.container)).toHaveLength(0);
    expect(
      mounted.container.querySelectorAll("#settings-tabpanel .field--readonly").length,
    ).toBeGreaterThan(0);

    await unmount(mounted);
  });

  it("renders the models surface as plain values with no form control", async () => {
    const mounted = await mount("models", true);

    expect(mounted.container.textContent).toContain("Default model");
    expect(mounted.container.textContent).toContain("gpt-review");
    expect(panelControls(mounted.container)).toHaveLength(0);

    await unmount(mounted);
  });

  it("reports each secret as configured, offers no add form and no delete, and echoes no value", async () => {
    const mounted = await mount("secrets", true);

    expect(mounted.container.textContent).toContain("PROVIDER_TOKEN");
    expect(mounted.container.textContent).toContain("configured");
    // The add form's two inputs — including the password field — are gone entirely.
    expect(panelControls(mounted.container)).toHaveLength(0);
    expect(mounted.container.querySelector("input[type='password']")).toBeNull();
    // The add group keeps its heading so the nav rail still matches the panel, but it
    // holds a note instead of a form.
    const panel = mounted.container.querySelector("#settings-tabpanel");
    expect(panel?.textContent).toContain("read only");
    expect(panel?.querySelectorAll("button")).toHaveLength(0);
    expect(panel?.textContent).not.toContain("Delete");
    // No value, from either the local or the effective locator record.
    expect(panel?.textContent).not.toContain("secret-value");

    await unmount(mounted);
  });

  it("issues no patch, secret write, secret delete or provider test on any read-only surface", async () => {
    for (const surfaceId of ["general", "models", "secrets"]) {
      const mounted = await mount(surfaceId, true);
      await clickEverything(mounted.container);
      await unmount(mounted);
    }

    for (const writeMock of allWriteMocks()) {
      expect(writeMock).not.toHaveBeenCalled();
    }
  });

  it.each(["general", "models", "secrets"])("honors backend read_only on the live %s route without a frozen Run", async (surfaceId) => {
    const mounted = await mount(surfaceId, true, null);
    expect(currentDocument.inference_id).toBeNull();
    expect(panelControls(mounted.container)).toHaveLength(0);
    await clickEverything(mounted.container);
    for (const writeMock of allWriteMocks()) expect(writeMock).not.toHaveBeenCalled();
    await unmount(mounted);
  });
});
