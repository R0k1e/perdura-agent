// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { SettingsDocumentSurface } from "./SettingsRouteView";
import { createApiClient } from "@/infra/platform/apiClient";
import { DashboardContextDetailView, type DashboardScopedSettingsDocumentView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { queryKeys } from "@/infra/query/keys";
import { useContextDetailQuery } from "@/domains/personal/contextQueries";

vi.mock("@/app/workspaceStore", () => ({ useWorkspaceStore: (select: (state: { selectedSettingsSection: string }) => unknown) => select({ selectedSettingsSection: "permissions" }) }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ snapshotFromWorkspace: () => ({}), commitWorkspaceSnapshot: vi.fn() }) }));
vi.mock("@/infra/query/backendSectionQuery", () => ({ useBackendSectionQuery: () => ({ data: undefined }) }));
vi.mock("./ExecutionEnvironment", () => ({ ExecutionEnvironment: () => null }));
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: createApiClient("https://owner.example") }) }));

const REFUSED = 403;

function settings(network: boolean, revision: number, readOnly: boolean): DashboardScopedSettingsDocumentView {
  const values = { "execution.sandbox": "workspace-write", "execution.approval": "on-request", "execution.network": network, "execution.always_allow": [{ kind: "network", target: "example.com" }] };
  return {
    scope: "context", context_id: "owner", inference_id: null, revision, lineage: [], read_only: readOnly,
    surfaces: [{ id: "permissions", groups: [{ id: "policy", kind: "scoped-fields", field_keys: ["execution.sandbox", "execution.approval", "execution.network", "execution.always_allow"] }] }],
    fields: Object.entries(values).map(([key, value]) => ({ key, local_value: value, effective_value: value, title: key, description: "", section: "execution", control_kind: "text", editable: true, secret: false, supported_scopes: ["context"], inherited_from: "context", metadata: null })) as DashboardScopedSettingsDocumentView["fields"],
  };
}

const agent = (facts: object) => DashboardContextDetailView.parse({ context_id: "owner", layer: "child", parent_context_id: "workspace", title: "Reader", instructions: "Read", lifecycle: "open", revision: 7, cursor: "1", observed_at: 1, application_count: 0, responsible: null, ...facts });

const refusal = (lifecycle: string) => Response.json({ detail: { code: "forbidden", message: `context_not_open: Context owner is ${lifecycle}`, request_id: "refused", detail: { reason: "context_not_open", context_id: "owner", lifecycle } } }, { status: REFUSED });

const failed = () => Response.json({ detail: { code: "internal", message: "failed", request_id: "failed", detail: null } }, { status: 500 });

beforeEach(() => { globalThis.IS_REACT_ACT_ENVIRONMENT = true; });
afterEach(() => { vi.restoreAllMocks(); document.body.innerHTML = ""; });

/** The page's head holds this read; it states whether a message reopens the Agent. */
function Head({ api }: { api: ReturnType<typeof createApiClient> }) {
  useContextDetailQuery(api, { connectionId: "remote", contextId: "owner", inferenceId: null });
  return null;
}

async function openPermissions(answer: () => Response, afterChange: object) {
  const writes: { patch: { execution: object } }[] = [];
  let stored = settings(true, 7, false);
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    if (init?.method === "PATCH") {
      writes.push(JSON.parse(String(init.body)));
      const response = answer();
      if (response.ok) stored = settings(false, 8, false);
      return response.ok ? Response.json(stored) : response;
    }
    return new URL(String(input)).pathname.endsWith("/settings") ? Response.json(stored) : Response.json(agent(writes.length > 0 ? afterChange : {}));
  })));
  const api = createApiClient("https://owner.example");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><Head api={api} /><SettingsDocumentSurface api={api} connectionId="remote" target={{ scope: "context", contextId: "owner", inferenceId: null }} /></QueryClientProvider>));
  const network = () => container.querySelector<HTMLInputElement>('input[role="switch"]')!;
  await act(async () => { await vi.waitFor(() => { expect(network()).not.toBeNull(); expect(client.getQueryData(queryKeys.contextDetail("remote", "owner"))).toBeDefined(); }, untilObserved); });
  return { container, writes, network, close: async () => { await act(async () => root.unmount()); client.clear(); } };
}

const CONTROLS = [
  { control: "sandbox and approval", find: (page: HTMLElement) => page.querySelector<HTMLElement>('[role="radio"][aria-checked="false"]')! },
  { control: "network", find: (page: HTMLElement) => page.querySelector<HTMLElement>('[role="switch"]')! },
  { control: "always-allow", find: (page: HTMLElement) => page.querySelector<HTMLElement>(".permission-allow-list button")! },
];

it.each(CONTROLS)("states a refused $control change and shows the stored value", async ({ find }) => {
  const page = await openPermissions(() => refusal("closed"), { lifecycle: "closed", reopens_on_message: true });
  try {
    const before = page.container.querySelector(".permission-allow-list")?.textContent;
    const checked = () => [page.network().checked, ...[...page.container.querySelectorAll('[role="radio"]')].map(item => item.getAttribute("aria-checked"))];
    const stored = checked();
    expect(stored).toContain("true");
    await act(async () => find(page.container).click());
    await act(async () => { await vi.waitFor(() => expect(page.container.querySelector(".failure-note")?.textContent).toContain(t("failure.closedAgentRecovery")), untilObserved); });
    expect(page.container.querySelector(".failure-note__statement")?.textContent).toBe(t("failure.agentClosed"));
    expect(checked()).toEqual(stored);
    expect(page.container.querySelector(".permission-allow-list")?.textContent).toBe(before);
  } finally { await page.close(); }
});

it("promises no reopening for an Agent that a message does not reopen", async () => {
  const page = await openPermissions(() => refusal("closed"), { lifecycle: "closed" });
  try {
    await act(async () => page.network().click());
    await act(async () => { await vi.waitFor(() => expect(page.container.querySelector(".failure-note__statement")?.textContent).toBe(t("failure.agentClosed")), untilObserved); });
    expect(page.container.textContent).not.toContain(t("failure.closedAgentRecovery"));
  } finally { await page.close(); }
});

it("sends the next change after a failed one", async () => {
  let refused = true;
  const page = await openPermissions(() => {
    if (!refused) return Response.json({});
    refused = false;
    return failed();
  }, {});
  try {
    await act(async () => page.network().click());
    await act(async () => { await vi.waitFor(() => expect(page.container.querySelector(".failure-note")).not.toBeNull(), untilObserved); });
    expect(page.network().checked).toBe(true);
    await act(async () => page.network().click());
    await act(async () => { await vi.waitFor(() => expect(page.network().checked).toBe(false), untilObserved); });
    expect(page.container.querySelector(".failure-note")).toBeNull();
    expect(page.writes).toHaveLength(2);
  } finally { await page.close(); }
});

it("retries a change queued behind the failed one together with it", async () => {
  let refused = true;
  const page = await openPermissions(() => {
    if (!refused) return Response.json({});
    refused = false;
    return failed();
  }, {});
  try {
    await act(async () => { page.network().click(); CONTROLS[2].find(page.container).click(); });
    await act(async () => { await vi.waitFor(() => expect(page.container.querySelector(".failure-note")).not.toBeNull(), untilObserved); });
    await act(async () => [...page.container.querySelectorAll("button")].find((button) => button.textContent === t("settings.scopedSection.retrySave"))!.click());
    await act(async () => { await vi.waitFor(() => expect(page.container.querySelector(".failure-note")).toBeNull(), untilObserved); });
    expect(page.writes.map(({ patch }) => patch.execution)).toEqual([{ network: false }, { network: false, always_allow: [] }]);
  } finally { await page.close(); }
});
