// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { NoticeStoreProvider } from "@/app/noticeStore";
import { createApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { SettingsDocumentSurface } from "./SettingsRouteView";

const navigation = vi.hoisted(() => ({ commitWorkspaceSnapshot: vi.fn(), snapshotFromWorkspace: vi.fn(() => ({})) }));
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: createApiClient("https://instance.example") }) }));
const selection = vi.hoisted(() => ({ section: "diagnostics" }));
vi.mock("@/app/workspaceStore", () => ({ useWorkspaceStore: (select: (state: { selectedSettingsSection: string }) => unknown) => select({ selectedSettingsSection: selection.section }) }));
vi.mock("@/domains/observability/ObservabilityRouteView", () => ({ ObservabilityRouteView: () => <div className="diagnostics-board-stub" /> }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => navigation }));
vi.mock("@/infra/query/backendSectionQuery", () => ({ useBackendSectionQuery: () => ({ isLoading: false, data: undefined, error: null }) }));

afterEach(() => { vi.restoreAllMocks(); navigation.commitWorkspaceSnapshot.mockClear(); });

it("reads native diagnostics controls and patches their real Instance HTTP boundary", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fields = [
    { key: "diagnostics.trace_enabled", control_kind: "boolean", local_value: false, effective_value: false, metadata: { restart_required: true } },
    { key: "diagnostics.retention_max_diagnostics", control_kind: "number", local_value: 500, effective_value: 500, metadata: { restart_required: true } },
    { key: "diagnostics.evaluation_preset", control_kind: "boolean", local_value: false, effective_value: false, metadata: { restart_required: true } },
  ].map((field) => ({ ...field, section: "diagnostics", editable: true, secret: false, supported_scopes: ["instance"], inherited_from: "instance" }));
  const document = { scope: "instance", context_id: null, inference_id: null, revision: 3, lineage: [], read_only: false, surfaces: [{ id: "diagnostics", groups: [{ id: "diagnostics-capture", kind: "scoped-fields", field_keys: fields.map((field) => field.key) }] }], fields };
  const writes: RequestInit[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    expect(input.toString()).toBe("https://instance.example/ui-api/v1/settings/instance");
    if (init?.method === "PATCH") writes.push(init);
    return Response.json(document);
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = window.document.createElement("div"); window.document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><SettingsDocumentSurface api={createApiClient("https://instance.example")} connectionId="instance" target={{ scope: "instance" }} /></NoticeStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain(t("settings.builtIn.groups.diagnosticsCapture")), untilObserved); });
    // One restart note for the whole capture group, carried by its first field.
    expect(container.textContent?.split(t("settings.scopedSection.restartRequired"))).toHaveLength(2);
    const checkbox = container.querySelector<HTMLInputElement>('input[type="checkbox"]');
    expect(checkbox).not.toBeNull();
    await act(async () => checkbox?.click());
    await act(async () => { await vi.waitFor(() => expect(writes).toHaveLength(1), untilObserved); });
    expect(JSON.parse(String(writes[0]?.body))).toEqual({ diagnostics: { trace_enabled: true } });
    expect(new Headers(writes[0]?.headers).get("Idempotency-Key")).toBeTruthy();
    expect(fetch.mock.calls[0]?.[1]?.method).toBe("GET");
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

const CAPTURE_KEY = "diagnostics.trace_enabled";
const PATH_KEY = "system.repo_root";
const diagnosticsDocument = {
  scope: "instance", context_id: null, inference_id: null, revision: 3, lineage: [], read_only: false,
  surfaces: [{ id: "diagnostics", groups: [
    { id: "diagnostics-capture", kind: "scoped-fields", field_keys: [CAPTURE_KEY] },
    { id: "system-paths", kind: "scoped-fields", field_keys: [PATH_KEY] },
  ] }],
  fields: [
    { key: CAPTURE_KEY, section: "diagnostics", control_kind: "boolean", local_value: false, effective_value: false, metadata: { restart_required: true }, editable: true },
    { key: PATH_KEY, section: "system", control_kind: "path", local_value: null, effective_value: "/workspace/project", metadata: null, editable: false },
  ].map((field) => ({ ...field, secret: false, supported_scopes: ["instance"], inherited_from: "instance" })),
};

async function mountDiagnostics(respond: () => Response | Promise<Response>) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  selection.section = "diagnostics";
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(vi.fn<typeof globalThis.fetch>().mockImplementation(async () => respond())));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = window.document.createElement("div"); window.document.body.append(container); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><SettingsDocumentSurface api={createApiClient("https://instance.example")} connectionId="instance" target={{ scope: "instance" }} /></NoticeStoreProvider></QueryClientProvider>));
  return { container, client, unmount: async () => { await act(async () => root.unmount()); container.remove(); client.clear(); } };
}
const follows = (earlier: Element | null, later: Element | null) => earlier !== null && later !== null && (earlier.compareDocumentPosition(later) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0;

it("orders capture settings, then the diagnostics board, and renders no separate paths section", async () => {
  const { container, unmount } = await mountDiagnostics(() => Response.json(diagnosticsDocument));
  try {
    await act(async () => { await vi.waitFor(() => expect(container.querySelector("#settings-group-system-paths")).not.toBeNull(), untilObserved); });
    const capture = container.querySelector("#settings-group-diagnostics-capture");
    const board = container.querySelector(".diagnostics-board-stub");
    const paths = container.querySelector("#settings-group-system-paths");
    expect(capture).not.toBeNull();
    expect(follows(capture, board)).toBe(true);
    expect(follows(paths, board)).toBe(true);
    expect(container.querySelector(".settings-path-value")).toBeNull();
  } finally { await unmount(); }
});

it("still renders the diagnostics board when the settings document cannot be read", async () => {
  const { container, unmount } = await mountDiagnostics(() => Response.json({ detail: { code: "internal", message: "Settings unavailable", request_id: "settings-read" } }, { status: 500 }));
  try {
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".diagnostics-board-stub")).not.toBeNull(), untilObserved); });
    expect(container.querySelector("#settings-group-diagnostics-capture")).toBeNull();
    expect(container.querySelector("#settings-group-system-paths")).toBeNull();
    expect(container.querySelector('[role="tab"][aria-selected="true"]')?.textContent).toBe(t("personal.runtimeDiagnostics"));
  } finally { await unmount(); }
});

it.each([
  { key: CAPTURE_KEY, title: () => t("settings.builtIn.fields.diagnosticsTraceEnabled.title") },
  { key: PATH_KEY, title: () => t("settings.builtIn.fields.repoRoot.title") },
])("finds the $key field through search and opens the diagnostics surface", async ({ title }) => {
  const { container, unmount } = await mountDiagnostics(() => Response.json(diagnosticsDocument));
  try {
    await act(async () => { await vi.waitFor(() => expect(container.querySelector("#settings-group-system-paths")).not.toBeNull(), untilObserved); });
    const input = container.querySelector<HTMLInputElement>("#settings-nav-search")!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, title());
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const result = [...container.querySelectorAll<HTMLButtonElement>('[role="option"]')].find((option) => option.querySelector("strong")?.textContent === title());
    expect(result).toBeDefined();
    await act(async () => result?.click());
    expect(navigation.commitWorkspaceSnapshot).toHaveBeenCalledWith(expect.objectContaining({ settingsSection: "diagnostics" }), "push");
  } finally { await unmount(); }
});
