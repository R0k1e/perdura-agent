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
import { NoticeStoreProvider } from "@/app/noticeStore";
import { t } from "@/infra/i18n/t";
import { queryKeys } from "@/infra/query/keys";
import { useContextDetailQuery } from "@/domains/personal/contextQueries";

const shown = vi.hoisted(() => ({ section: "permissions" }));
vi.mock("@/app/workspaceStore", () => ({ useWorkspaceStore: (select: (state: { selectedSettingsSection: string }) => unknown) => select({ selectedSettingsSection: shown.section }) }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ snapshotFromWorkspace: () => ({}), commitWorkspaceSnapshot: vi.fn() }) }));
vi.mock("@/infra/query/backendSectionQuery", () => ({ useBackendSectionQuery: () => ({ data: undefined }) }));
vi.mock("./ExecutionEnvironment", () => ({ ExecutionEnvironment: () => null }));
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: createApiClient("https://owner.example") }) }));

const REFUSED = 403;
const OWNER = { connectionId: "remote", contextId: "owner", inferenceId: null };

type SettingsDocument = DashboardScopedSettingsDocumentView;

type Field = SettingsDocument["fields"][number];

const field = (key: Field["key"], value: Field["local_value"], facts: Pick<Field, "section" | "control_kind" | "supported_scopes" | "inherited_from"> & Partial<Field>): Field => ({ key, local_value: value, effective_value: value, editable: true, secret: false, metadata: null, ...facts });

/** The whole Instance's permissions; no Agent has settings of this kind. */
function permissions(network: boolean, allowed = true): SettingsDocument {
  const facts = { section: "execution", control_kind: "text", supported_scopes: ["instance"], inherited_from: "instance" } satisfies Partial<Field>;
  return {
    scope: "instance", context_id: null, inference_id: null, revision: null, lineage: [], read_only: false,
    surfaces: [{ id: "permissions", groups: [{ id: "policy", kind: "scoped-fields", field_keys: ["execution.sandbox", "execution.approval", "execution.network", "execution.always_allow"] }] }],
    fields: [
      field("execution.sandbox", "workspace-write", facts), field("execution.approval", "on-request", facts), field("execution.network", network, facts),
      field("execution.always_allow", allowed ? [{ kind: "network", target: "example.com" }] : [], facts),
    ],
  };
}

/** One Agent's own default model. */
function agentModel(model: string, revision: number): SettingsDocument {
  return {
    scope: "context", context_id: "owner", inference_id: null, revision, lineage: [], read_only: false,
    surfaces: [{ id: "models", groups: [{ id: "default-model", kind: "default-model", field_keys: ["models.default_model_id"] }] }],
    fields: [field("models.default_model_id", model, { section: "models", control_kind: "default_model", supported_scopes: ["context"], inherited_from: "context", metadata: { available_model_ids: ["a", "b"] } })],
  };
}

const agent = (facts: object) => DashboardContextDetailView.parse({ context_id: "owner", layer: "child", parent_context_id: "workspace", title: "Reader", instructions: "Read", lifecycle: "open", revision: 7, cursor: "1", observed_at: 1, application_count: 0, responsible: null, ...facts });

const refused = () => Response.json({ detail: { code: "forbidden", message: "context_not_open: Context owner is closed", request_id: "refused", detail: { reason: "context_not_open", context_id: "owner", lifecycle: "closed" } } }, { status: REFUSED });
const failed = () => Response.json({ detail: { code: "internal", message: "failed", request_id: "failed", detail: null } }, { status: 500 });

beforeEach(() => { globalThis.IS_REACT_ACT_ENVIRONMENT = true; });
afterEach(() => { vi.restoreAllMocks(); document.body.innerHTML = ""; });

/** The page's head holds this read; it states whether a message reopens the Agent. */
function Head({ api }: { api: ReturnType<typeof createApiClient> }) {
  useContextDetailQuery(api, OWNER);
  return null;
}

/** A settings page whose first change gets `first`; the server stores `saved` on any later one. */
async function openSettings(page: { stored: SettingsDocument; saved: SettingsDocument; first: () => Response; afterChange?: object }) {
  shown.section = page.stored.surfaces[0].id;
  const writes: Record<string, unknown>[] = [];
  let stored = page.stored;
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    if (init?.method === "PATCH") {
      writes.push(JSON.parse(String(init.body)));
      if (writes.length === 1) return page.first();
      stored = page.saved;
      return Response.json(stored);
    }
    const pathname = new URL(String(input)).pathname;
    if (pathname.endsWith("/task-permissions")) return Response.json({ contexts: [], unavailable: [] });
    return pathname.includes("/settings") ? Response.json(stored) : Response.json(agent(writes.length > 0 ? page.afterChange ?? {} : {}));
  })));
  const api = createApiClient("https://owner.example");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  const target = page.stored.scope === "instance" ? { scope: "instance" } as const : { scope: "context", contextId: "owner", inferenceId: null } as const;
  await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><Head api={api} /><SettingsDocumentSurface api={api} connectionId="remote" target={target} /></NoticeStoreProvider></QueryClientProvider>));
  const observe = (seen: () => void) => act(async () => { await vi.waitFor(seen, untilObserved); });
  await observe(() => { expect(container.querySelector(CONTROL)).not.toBeNull(); expect(client.getQueryData(queryKeys.contextDetail("remote", "owner"))).toBeDefined(); });
  return {
    container, observe, writes,
    network: () => container.querySelector<HTMLInputElement>('input[role="switch"]')!,
    statement: () => container.querySelector(".failure-note__statement")?.textContent,
    close: async () => { await act(async () => root.unmount()); client.clear(); },
  };
}

const CONTROL = 'input[role="switch"], [aria-haspopup="listbox"]';

const CONTROLS = [
  { control: "sandbox and approval", find: (page: HTMLElement) => page.querySelector<HTMLElement>('[role="radio"][aria-checked="false"]')! },
  { control: "network", find: (page: HTMLElement) => page.querySelector<HTMLElement>('input[role="switch"]')! },
  { control: "always-allow", find: (page: HTMLElement) => page.querySelector<HTMLElement>(".permission-allow-list button")! },
];

it.each(CONTROLS)("states a failed $control change and shows the stored value", async ({ find }) => {
  const page = await openSettings({ stored: permissions(true), saved: permissions(false), first: failed });
  try {
    const values = () => [page.network().checked, page.container.querySelector(".permission-allow-list")?.textContent, ...[...page.container.querySelectorAll('[role="radio"]')].map(item => item.getAttribute("aria-checked"))];
    const stored = values();
    expect(stored).toContain("true");
    await act(async () => find(page.container).click());
    await page.observe(() => expect(page.statement()).toBe(t("failure.kind.internal")));
    expect(values()).toEqual(stored);
    const buttons = [...page.container.querySelectorAll("button")].map((button) => button.textContent);
    expect(buttons).toContain(t("settings.scopedSection.reloadStoredSettings"));
    expect(buttons).not.toContain(t("settings.scopedSection.reloadSettings"));
  } finally { await page.close(); }
});

it("sends the next permission change after a failed one", async () => {
  const page = await openSettings({ stored: permissions(true), saved: permissions(false), first: failed });
  try {
    await act(async () => page.network().click());
    await page.observe(() => expect(page.statement()).toBeDefined());
    expect(page.network().checked).toBe(true);
    await act(async () => page.network().click());
    await page.observe(() => expect(page.network().checked).toBe(false));
    expect(page.statement()).toBeUndefined();
    expect(page.writes).toHaveLength(2);
  } finally { await page.close(); }
});

it("retries a change queued behind the failed one together with it", async () => {
  const page = await openSettings({ stored: permissions(true), saved: permissions(false, false), first: failed });
  try {
    await act(async () => { page.network().click(); CONTROLS[2].find(page.container).click(); });
    await page.observe(() => expect(page.statement()).toBeDefined());
    await act(async () => [...page.container.querySelectorAll("button")].find((button) => button.textContent === t("settings.scopedSection.retrySave"))!.click());
    await page.observe(() => expect(page.statement()).toBeUndefined());
    expect(page.writes).toEqual([{ execution: { network: false } }, { execution: { network: false }, revoke_always_allow: [{ kind: "network", target: "example.com", extent: "exact" }] }]);
  } finally { await page.close(); }
});

async function chooseModel(container: HTMLElement, name: string) {
  await act(async () => container.querySelector<HTMLElement>('[aria-haspopup="listbox"]')!.click());
  const option = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((candidate) => candidate.textContent === name)!;
  await act(async () => { option.dispatchEvent(new MouseEvent("mousedown", { bubbles: true })); option.click(); });
}

it.each([
  { agent: "a message reopens", afterChange: { lifecycle: "closed", reopens_on_message: true }, recovery: true },
  { agent: "no message reopens", afterChange: { lifecycle: "closed" }, recovery: false },
])("says that an Agent $agent is closed when it refuses its model", async ({ afterChange, recovery }) => {
  const page = await openSettings({ stored: agentModel("a", 7), saved: agentModel("b", 8), first: refused, afterChange });
  try {
    await chooseModel(page.container, "b");
    await page.observe(() => { expect(page.statement()).toBe(t("failure.agentClosed")); expect(page.container.textContent?.includes(t("failure.closedAgentRecovery"))).toBe(recovery); });
    expect(page.container.querySelector('[aria-haspopup="listbox"]')?.textContent).toContain("a");
    // Once a message reopened it, the same choice is sent again.
    await chooseModel(page.container, "b");
    await page.observe(() => expect(page.statement()).toBeUndefined());
    expect(page.writes).toHaveLength(2);
  } finally { await page.close(); }
});
