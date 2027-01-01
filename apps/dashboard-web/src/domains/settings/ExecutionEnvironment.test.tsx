// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { ExecutionEnvironment } from "./ExecutionEnvironment";

vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: createApiClient("https://instance.example") }) }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({ activeConnection: { id: "instance" } }) }));
afterEach(() => vi.restoreAllMocks());
const settings = { scope: "instance", context_id: null, inference_id: null, revision: 1, lineage: [], read_only: false, surfaces: [], fields: [] };
const DAY = 24 * 60 * 60;
const report = (code: string | null = "optional-unavailable", measuredAt: number = Date.now() / 1000 - 2 * DAY) => ({ profile: "runtime", status: "ok", measured_at: measuredAt, items: [
  { id: "runtime.core", title: "Core", status: "ok", message: "Core available", guide: "", code: null },
  { id: "runtime.playwright", title: "Browser", status: "ok", message: "Browser measurement", guide: "./scripts/install.sh --with-browser", code },
] });
async function render() {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><ExecutionEnvironment /></QueryClientProvider>));
  return { container, remount: async () => {
    await act(async () => root.render(<QueryClientProvider client={client}><div /></QueryClientProvider>));
    await act(async () => root.render(<QueryClientProvider client={client}><ExecutionEnvironment /></QueryClientProvider>));
  }, dispose: async () => { await act(async () => root.unmount()); container.remove(); client.clear(); } };
}
const tone = (container: HTMLElement, id: string) => container.querySelector(`[data-capability="${id}"] [role="status"]`)?.getAttribute("data-tone");
const isCheck = (init: RequestInit | undefined) => init?.method === "POST";

it.each([
  ["older than a day", report()],
  ["without runtime checks", { profile: "quick", status: "ok", measured_at: Date.now() / 1000, items: [] }],
  ["never measured", { ...report(), measured_at: null }],
])("checks once on a visit whose stored report is %s, and the recheck button checks again", async (_case, stored) => {
  const checks: unknown[] = [];
  const businessFetch0 = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    if (input.toString().endsWith("/settings/instance")) return Response.json(settings);
    if (!isCheck(init)) return Response.json(stored);
    checks.push(JSON.parse(String(init?.body)));
    return Response.json(report(checks.length === 1 ? "optional-unavailable" : null));
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(businessFetch0));
  const { container, dispose } = await render();
  try {
    await act(async () => { await vi.waitFor(() => expect(tone(container, "runtime.core")).toBe("ok"), untilObserved); });
    expect(checks).toEqual([{ profile: "runtime" }]);
    expect(tone(container, "runtime.playwright")).toBe("warning");
    expect([...container.querySelectorAll("details")].every((detail) => !detail.open)).toBe(true);
    await act(async () => container.querySelector<HTMLButtonElement>('[data-action="recheck-environment"]')?.click());
    await act(async () => { await vi.waitFor(() => expect(tone(container, "runtime.playwright")).toBe("ok"), untilObserved); });
    expect(checks).toHaveLength(2);
    expect(container.querySelector(".environment-preparation-command")).toBeNull();
  } finally { await dispose(); }
});

it("shows a stored report from the last day with its measured time and checks nothing on repeated visits", async () => {
  const checks: RequestInit[] = [];
  const businessFetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    if (input.toString().endsWith("/settings/instance")) return Response.json(settings);
    if (isCheck(init)) checks.push(init as RequestInit);
    return Response.json(report("optional-unavailable", Date.now() / 1000 - 60));
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(businessFetch));
  const { container, remount, dispose } = await render();
  try {
    await act(async () => { await vi.waitFor(() => expect(tone(container, "runtime.core")).toBe("ok"), untilObserved); });
    expect(container.querySelector(".environment-measured")).not.toBeNull();
    await remount();
    await act(async () => { await vi.waitFor(() => expect(tone(container, "runtime.core")).toBe("ok"), untilObserved); });
    expect(checks).toEqual([]);
  } finally { await dispose(); }
});

it("disables rechecking while automatic measurement is pending", async () => {
  let complete: ((response: Response) => void) | undefined;
  const businessFetch1 = vi.fn<typeof globalThis.fetch>().mockImplementation((input, init) => input.toString().endsWith("/settings/instance") ? Promise.resolve(Response.json(settings)) : !isCheck(init) ? Promise.resolve(Response.json(report())) : new Promise<Response>((resolve) => { complete = resolve; }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(businessFetch1));
  const { container, dispose } = await render();
  try {
    await act(async () => { await vi.waitFor(() => expect(complete).toBeDefined(), untilObserved); });
    expect(container.querySelector<HTMLButtonElement>('[data-action="recheck-environment"]')?.disabled).toBe(true);
    await act(async () => { complete?.(Response.json(report())); });
    await act(async () => { await vi.waitFor(() => expect(tone(container, "runtime.core")).toBe("ok"), untilObserved); });
    expect(container.querySelector<HTMLButtonElement>('[data-action="recheck-environment"]')?.disabled).toBe(false);
  } finally { await dispose(); }
});

it("keeps a read-only operator from issuing a measurement write", async () => {
  const writes: RequestInit[] = [];
  const businessFetch2 = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    if (init?.method === "POST") writes.push(init);
    return Response.json(input.toString().endsWith("/settings/instance") ? { ...settings, read_only: true } : report());
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(businessFetch2));
  const { container, dispose } = await render();
  try {
    await act(async () => { await vi.waitFor(() => expect(tone(container, "runtime.core")).toBe("ok"), untilObserved); });
    const button = container.querySelector<HTMLButtonElement>('[data-action="recheck-environment"]');
    expect(button?.disabled).toBe(true);
    await act(async () => button?.click());
    expect(writes).toEqual([]);
  } finally { await dispose(); }
});

it("retains measured evidence after a failed recheck and allows an explicit retry", async () => {
  let attempts = 0;
  const businessFetch3 = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    if (input.toString().endsWith("/settings/instance")) return Response.json(settings);
    if (!isCheck(init)) return Response.json(report());
    if (++attempts === 2) throw new TypeError("Host unavailable");
    return Response.json(report());
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(businessFetch3));
  const { container, dispose } = await render();
  try {
    await act(async () => { await vi.waitFor(() => expect(tone(container, "runtime.core")).toBe("ok"), untilObserved); });
    const button = container.querySelector<HTMLButtonElement>('[data-action="recheck-environment"]');
    await act(async () => button?.click());
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".failure-note")).not.toBeNull(), untilObserved); });
    expect(tone(container, "runtime.core")).toBe("ok");
    expect(button?.disabled).toBe(false);
    await act(async () => button?.click());
    await act(async () => { await vi.waitFor(() => expect(attempts).toBe(3), untilObserved); });
  } finally { await dispose(); }
});
