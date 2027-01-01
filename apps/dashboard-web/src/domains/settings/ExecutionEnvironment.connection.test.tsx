// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act, type PropsWithChildren } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { AppProviders } from "@/app/providers";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { getRuntimeServices } from "@/app/runtimeServices";
import { ClientConnectionKind, persistClientConnectionBook } from "@/infra/platform/connectionBook";
import { queryKeys } from "@/infra/query/keys";
import { ExecutionEnvironment } from "./ExecutionEnvironment";
import { setApiCredential } from "@/infra/platform/apiCredentials";

vi.mock("@/app/NativeProjectionReconciler", () => ({ NativeProjectionReconciler: ({ children }: PropsWithChildren) => children }));
vi.mock("@/app/PreferredTimeZoneSync", () => ({ PreferredTimeZoneSync: () => null }));
vi.mock("@/infra/platform/runtime", () => ({ createPlatformRuntime: () => ({ mode: "desktop-app", openExternal() {} }) }));
vi.mock("@/app/NativeConnectionDeepLinkGate", () => ({ NativeConnectionDeepLinkGate: ({ children }: PropsWithChildren) => children }));
vi.mock("@tauri-apps/api/event", () => ({ listen: vi.fn(async () => () => undefined) }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn(async () => ({ refusal: null, exit: null, output: [] })) }));

afterEach(() => {
  getRuntimeServices().queryClient.clear(); window.localStorage.clear(); vi.restoreAllMocks();
  for (const origin of ["https://a.test.ts.net", "https://b.test.ts.net", "http://127.0.0.1:8765"]) setApiCredential(origin, null);
  delete window.__PERDURA_DESKTOP__;
});

function ConnectionControls() {
  const { activeConnection, setActiveConnection } = useClientConnectionState();
  return <><span data-connection={activeConnection?.id}>connected</span><button data-switch="b" onClick={() => setActiveConnection("b")}>B</button><ExecutionEnvironment /></>;
}

it.each(["success", "failure"])("keeps a pending A recheck and its %s outcome scoped while the real connection provider switches to B", async (outcome) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  window.__PERDURA_DESKTOP__ = { runtimeOrigin: "http://127.0.0.1:8765" };
  for (const origin of ["https://a.test.ts.net", "https://b.test.ts.net", "http://127.0.0.1:8765"]) setApiCredential(origin, "connection-fixture");
  const client = getRuntimeServices().queryClient;
  client.setDefaultOptions({ queries: { retry: false }, mutations: { retry: false } });
  persistClientConnectionBook("desktop-app", { activeId: "a", entries: ["a", "b"].map((id) => ({ id, kind: ClientConnectionKind.Remote, label: `${id}.test.ts.net`, apiBaseUrl: `https://${id}.test.ts.net` })) });
  const report = (message: string) => ({ profile: "runtime", status: "ok", items: [{ id: "runtime.core", title: "Core", status: "ok", message, guide: "", code: null, requires_sudo: false }] });
  const originalA = report("Original A core");
  const originalB = report("Original B core");
  const refreshedA = report("Refreshed A core");
  let aChecks = 0;
  let resolveA: ((value: Response) => void) | undefined;
  let rejectA: ((reason: Error) => void) | undefined;
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(async (input, init) => {
    const url = new URL(input.toString());
    if (url.pathname.endsWith("/backend/section")) return Response.json({ access: { local_url: "http://127.0.0.1", remote_url: null } });
    if (url.pathname.endsWith("/settings/instance")) return Response.json({ scope: "instance", context_id: null, inference_id: null, revision: 1, lineage: [], read_only: false, surfaces: [], fields: [] });
    if (init?.method === "POST") {
      if (url.origin === "https://b.test.ts.net") return Response.json(originalB);
      if (++aChecks === 1) return Response.json(originalA);
      return new Promise<Response>((resolve, reject) => { resolveA = resolve; rejectA = reject; });
    }
    expect(url.pathname).toBe("/ui-api/v1/health");
    return Response.json(url.hostname.startsWith("a.") ? originalA : originalB);
  }));
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<AppProviders><ConnectionControls /></AppProviders>));
    await act(async () => { await vi.waitFor(() => { expect(container.querySelector('[data-connection="a"]')?.textContent).toBe("connected"); expect(container.textContent).toContain("Original A core"); }, untilObserved); });
    await act(async () => container.querySelector<HTMLButtonElement>('[data-action="recheck-environment"]')?.click());
    await act(async () => { await vi.waitFor(() => expect(resolveA).toBeDefined(), untilObserved); });
    await act(async () => container.querySelector<HTMLButtonElement>('[data-switch="b"]')?.click());
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Original B core"), untilObserved); });
    expect.soft(container.querySelector<HTMLButtonElement>('[data-action="recheck-environment"]')?.disabled).toBe(false);
    await act(async () => { if (outcome === "success") resolveA?.(Response.json(refreshedA)); else rejectA?.(new Error("A check failed")); });
    await act(async () => { await vi.waitFor(() => expect(client.isFetching({ queryKey: queryKeys.runtimeCapabilities("a") })).toBe(0), untilObserved); });
    expect(client.getQueryData(queryKeys.runtimeCapabilities("b"))).toEqual(originalB);
    expect(client.getQueryData(queryKeys.runtimeCapabilities("a"))).toEqual(originalA);
    expect(container.textContent).toContain("Original B core");
    expect(container.textContent).not.toContain("the previous report is retained");
    expect(container.querySelector<HTMLButtonElement>('[data-action="recheck-environment"]')?.disabled).toBe(false);
  } finally { await act(async () => root.unmount()); container.remove(); }
});
