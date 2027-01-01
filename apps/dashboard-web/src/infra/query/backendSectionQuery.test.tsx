// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { useBackendSectionQuery } from "./backendSectionQuery";
import { useProductUpdateSummary } from "@/app/useProductUpdateSummary";
import { PersonalSpaceCard } from "@/shell/PersonalSpaceCard";
import { ConnectionsGroup } from "@/domains/settings/BackendSection";
import { createApiClient } from "@/infra/platform/apiClient";
import { queryBelongsToConnection, queryKeys } from "./keys";
import { DEMO_BACKEND_SECTIONS } from "@/domains/settings/__tests__/backendSectionFixtures";

const remote = { id: "remote-id", kind: "remote", label: "Remote owner", apiBaseUrl: "https://owner.example-tailnet.ts.net" };
let selected = remote;
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: createApiClient(selected.apiBaseUrl), clientFor: (origin: string) => createApiClient(origin || "http://127.0.0.1:8000"), runtime: { mode: "desktop-app" } }) }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({ activeConnection: selected, connectionBook: { activeId: selected.id, entries: [selected] }, loading: false }) }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openCenter: vi.fn() }) }));
vi.mock("@/app/workspaceShellStore", () => ({ useWorkspaceShellStore: () => ({ setUpdateDialogOpen: vi.fn() }) }));

function ReadSurface() {
  const section = useBackendSectionQuery();
  const update = useProductUpdateSummary();
  return <><output>{section.data?.access.host_login_name} {update.data?.current_backend_version}</output><PersonalSpaceCard /><ConnectionsGroup anchorId="connections" sectionQuery={section} /></>;
}

it("uses the same selected owner for backend reads, access actions and footer, and reconnects its actual hook caches", async () => {
  selected = remote;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const requests: string[] = [];
  let revision = 1;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    const url = String(input); requests.push(url);
    if (url.includes("remote-access/enable") && init?.method === "POST") return Response.json(DEMO_BACKEND_SECTIONS.enabled.access);
    if (url.includes("/health")) return Response.json({ profile: "quick", status: "ok", items: [] });
    if (url.includes("product/update-summary")) return Response.json({ current_backend_version: `owner-${revision}`, current_product_version: "1", latest_product_version: "1", status: "up-to-date", detail: "Current", guided_upgrade: { title: "Upgrade", summary: "Current", steps: [], primary_command: null, primary_url: null } });
    return Response.json({ ...DEMO_BACKEND_SECTIONS.disabled, access: { ...DEMO_BACKEND_SECTIONS.disabled.access, primary_action: "enable", host_login_name: `owner-${revision}` } });
  });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.appendChild(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ReadSurface /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector("output")?.textContent).toBe("owner-1 owner-1"), untilObserved); });
    expect(requests.every((url) => url.startsWith(remote.apiBaseUrl))).toBe(true);
    expect(container.querySelector(".personal-space-settings")?.textContent).toContain(remote.label);
    const actualKeys = client.getQueryCache().getAll().filter((query) => ["backend", "product-update"].includes(String(query.queryKey[0]))).map((query) => query.queryKey);
    // The section read, the update summary, and the pending-pairing read the Connection group owns.
    expect(actualKeys).toHaveLength(3);
    expect(actualKeys).toContainEqual(queryKeys.backendPairing(remote.id));
    expect(actualKeys.every((key) => queryBelongsToConnection(key, remote.id, remote.apiBaseUrl))).toBe(true);
    expect(actualKeys.some((key) => queryBelongsToConnection(key, "other-id", "https://other"))).toBe(false);
    const enable = container.querySelectorAll<HTMLButtonElement>(".settings-scope-option")[1];
    await act(async () => enable.click());
    expect(requests).toContain(`${remote.apiBaseUrl}/ui-api/v1/backend/remote-access/enable`);
    revision = 2;
    await act(async () => { await client.invalidateQueries({ predicate: (query) => queryBelongsToConnection(query.queryKey, remote.id, remote.apiBaseUrl) }); });
    await act(async () => { await vi.waitFor(() => expect(container.querySelector("output")?.textContent).toBe("owner-2 owner-2"), untilObserved); });
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); container.remove(); }
});

it("follows a stopped daemon that starts while Connection is open", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  let current = DEMO_BACKEND_SECTIONS["daemon-not-running"];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    if (String(input).includes("/health")) return Response.json({ profile: "quick", status: "ok", items: [] });
    if (String(input).includes("/pending")) return Response.json([]);
    return Response.json(current);
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  function AccessSurface() {
    const section = useBackendSectionQuery();
    return <><output>{section.data?.access.primary_action}</output><ConnectionsGroup anchorId="connections" sectionQuery={section} /></>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  vi.useFakeTimers();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><AccessSurface /></QueryClientProvider>));
    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(container.querySelector("output")?.textContent).toBe("setup");
    current = DEMO_BACKEND_SECTIONS.disabled;
    await act(async () => vi.advanceTimersByTimeAsync(5001));
    expect(container.querySelector("output")?.textContent).toBe("enable");
    current = DEMO_BACKEND_SECTIONS.enabled;
    await act(async () => vi.advanceTimersByTimeAsync(5001));
    expect(container.querySelector("output")?.textContent).toBe("disable");
  } finally {
    await act(async () => root.unmount());
    client.clear();
    vi.useRealTimers();
    vi.restoreAllMocks();
    container.remove();
  }
});

it("keeps an access acknowledgment with its dispatched connection after selection changes", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  selected = remote;
  let acknowledge!: (response: Response) => void;
  let answerFirst!: () => void;
  const firstAnswer = new Promise<void>((resolve) => { answerFirst = resolve; });
  const pending = new Promise<Response>((resolve) => { acknowledge = resolve; });
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    if (String(input).includes("remote-access/enable") && init?.method === "POST") return pending;
    if (String(input).includes("/health")) return Response.json({ profile: "quick", status: "ok", items: [] });
    await firstAnswer;
    return Response.json({ ...DEMO_BACKEND_SECTIONS.disabled, access: { ...DEMO_BACKEND_SECTIONS.disabled.access, primary_action: "enable", host_login_name: selected.id } });
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  function AccessSurface() {
    const section = useBackendSectionQuery();
    return <ConnectionsGroup anchorId="connections" sectionQuery={section} />;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.appendChild(container); const root = createRoot(container);
  const render = () => root.render(<QueryClientProvider client={client}><AccessSurface /></QueryClientProvider>);
  try {
    await act(async () => render());
    // Clicked before the first answer: nothing is chosen that the answer would drop.
    await act(async () => container.querySelectorAll<HTMLButtonElement>(".settings-scope-option")[1].click());
    expect(container.querySelectorAll(".settings-scope-option")[1].getAttribute("aria-pressed")).toBe("false");
    answerFirst();
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll<HTMLButtonElement>(".settings-scope-option")[1]?.disabled).toBe(false), untilObserved); });
    await act(async () => container.querySelectorAll<HTMLButtonElement>(".settings-scope-option")[1].click());
    selected = { ...remote, id: "other-owner", label: "Other owner", apiBaseUrl: "https://other.example-tailnet.ts.net" };
    await act(async () => render());
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("other-owner"), untilObserved); });
    const otherKey = queryKeys.backendSection(selected.id, "desktop-app");
    const before = client.getQueryData(otherKey);
    await act(async () => acknowledge(Response.json(DEMO_BACKEND_SECTIONS.enabled.access)));
    expect(client.getQueryData(otherKey)).toEqual(before);
  } finally { acknowledge(Response.json(DEMO_BACKEND_SECTIONS.enabled.access)); await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); container.remove(); selected = remote; }
});
