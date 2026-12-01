// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act, useEffect, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { AppProviders, useAppServices } from "./providers";
import { setApiCredential } from "@/infra/platform/apiCredentials";
import { getRuntimeServices } from "./runtimeServices";
import type { DesktopRuntimeStatus } from "@/infra/platform/desktopRuntime";

const shell = vi.hoisted(() => ({
  listeners: new Set<(event: { payload: DesktopRuntimeStatus }) => void>(),
  snapshot: { refusal: null, exit: null, output: [] } as DesktopRuntimeStatus,
}));
vi.mock("@/infra/platform/desktopRuntime", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/platform/desktopRuntime")>(),
  readDesktopApiToken: async () => "desktop-fixture",
  watchDesktopRuntimeStatus: async (onStatus: (status: DesktopRuntimeStatus) => void) => {
    const listener = (event: { payload: DesktopRuntimeStatus }) => onStatus(event.payload);
    shell.listeners.add(listener);
    onStatus(shell.snapshot);
    return () => { shell.listeners.delete(listener); };
  },
}));
vi.mock("@/infra/eventSourceLifecycle", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/eventSourceLifecycle")>(),
  openManagedEventSource: (await import("../../tests/support/mockEventStream")).mockEventStream,
}));
vi.mock("./runtimeServices", async () => {
  const { createClientRegistry } = await import("@/infra/platform/apiClient");
  const { QueryClient } = await import("@tanstack/react-query");
  const services = { clientRegistry: createClientRegistry("desktop-app"), queryClient: new QueryClient(), runtime: { mode: "desktop-app", openExternal() {} } };
  return { getRuntimeServices: () => services };
});
vi.mock("./NativeConnectionDeepLinkGate", () => ({ NativeConnectionDeepLinkGate: ({ children }: { children: ReactNode }) => children }));
vi.mock("./PreferredTimeZoneSync", () => ({ PreferredTimeZoneSync: () => null }));

class ProjectionSource extends EventTarget {
  static instances: ProjectionSource[] = [];
  onopen = null;
  close = vi.fn();
  constructor(readonly url: string) { super(); ProjectionSource.instances.push(this); }
}
function Reader() {
  const { api } = useAppServices();
  useEffect(() => { void api.fetch("/health"); }, [api]);
  return <p>{api.rootUrl()}</p>;
}
afterEach(() => {
  getRuntimeServices().queryClient.clear();
  for (const origin of ["http://127.0.0.1:8765", "http://127.0.0.1:8420", "https://host.tailnet.ts.net"]) setApiCredential(origin, null);
  shell.listeners.clear();
  vi.restoreAllMocks(); vi.unstubAllGlobals(); delete window.__PERDURA_DESKTOP__;
});

it("updates active requests and projection streams when attachment arrives and after reload", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  for (const origin of ["http://127.0.0.1:8765", "http://127.0.0.1:8420", "https://host.tailnet.ts.net"]) setApiCredential(origin, "desktop-fixture");
  window.localStorage.clear();
  window.__PERDURA_DESKTOP__ = { runtimeOrigin: "http://127.0.0.1:8765" };
  vi.stubGlobal("EventSource", ProjectionSource);
  ProjectionSource.instances = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ access: { remote_url: null, local_url: "http://127.0.0.1:8420" } }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  shell.snapshot = { refusal: null, exit: null, output: [] };
  const container = document.createElement("div");
  let root = createRoot(container);
  try {
    await act(async () => root.render(<AppProviders><Reader /></AppProviders>));
    await act(async () => { await vi.waitFor(() => expect(shell.listeners.size).toBe(2), untilObserved); });
    const initial = ProjectionSource.instances[0];
    const attached = { ...shell.snapshot, attachedOrigin: "http://127.0.0.1:8420" };
    await act(async () => shell.listeners.forEach((listener) => listener({ payload: attached })));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toBe("http://127.0.0.1:8420"), untilObserved); });
    expect(fetch).toHaveBeenCalledWith("http://127.0.0.1:8420/health", expect.objectContaining({ headers: expect.any(Headers) }));
    const healthCall = fetch.mock.calls.find(([input]) => input === "http://127.0.0.1:8420/health");
    expect(new Headers(healthCall?.[1]?.headers).get("Authorization")).toBe("Bearer desktop-fixture");
    expect(initial?.close).toHaveBeenCalledOnce();
    expect(ProjectionSource.instances.at(-1)?.url).toBe("http://127.0.0.1:8420/ui-api/v1/projections/events");
    await act(async () => root.unmount());
    // Every new native document receives the shell's initial globals again.
    window.__PERDURA_DESKTOP__ = { runtimeOrigin: "http://127.0.0.1:8765" };
    shell.snapshot = attached;
    root = createRoot(container);
    await act(async () => root.render(<AppProviders><Reader /></AppProviders>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toBe("http://127.0.0.1:8420"), untilObserved); });
    expect(ProjectionSource.instances.at(-1)?.url).toBe("http://127.0.0.1:8420/ui-api/v1/projections/events");
  } finally { await act(async () => root.unmount()); }
});

it("updates the local stream without replacing the selected remote connection", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  for (const origin of ["http://127.0.0.1:8765", "http://127.0.0.1:8420", "https://host.tailnet.ts.net"]) setApiCredential(origin, "desktop-fixture");
  const remote = "https://host.tailnet.ts.net";
  window.localStorage.setItem("perdura.client.connections", JSON.stringify({ activeId: "remote", entries: [{ id: "remote", kind: "remote", label: "host.tailnet.ts.net", apiBaseUrl: remote }] }));
  window.__PERDURA_DESKTOP__ = { runtimeOrigin: "http://127.0.0.1:8765" };
  shell.snapshot = { refusal: null, exit: null, output: [] };
  vi.stubGlobal("EventSource", ProjectionSource);
  ProjectionSource.instances = [];
  const businessFetch1 = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ access: { remote_url: null, local_url: remote } }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(businessFetch1));
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<AppProviders><Reader /></AppProviders>));
    await act(async () => { await vi.waitFor(() => expect(shell.listeners.size).toBe(1), untilObserved); });
    const remoteStream = ProjectionSource.instances.find((source) => source.url.startsWith(remote));
    await act(async () => shell.listeners.forEach((listener) => listener({ payload: { ...shell.snapshot, attachedOrigin: "http://127.0.0.1:8420" } })));
    expect(container.textContent).toBe(remote);
    expect(remoteStream?.close).toHaveBeenCalledTimes(0);
    expect(ProjectionSource.instances.at(-1)?.url).toBe("http://127.0.0.1:8420/ui-api/v1/projections/events");
  } finally { await act(async () => root.unmount()); window.localStorage.clear(); }
});
