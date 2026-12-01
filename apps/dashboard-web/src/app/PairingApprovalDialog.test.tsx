// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { PairingApprovalDialog } from "./PairingApprovalDialog";
import { NativeProjectionReconciler } from "./NativeProjectionReconciler";
import { createApiClient } from "@/infra/platform/apiClient";
import type { DashboardPendingDeviceView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";

const connection = { id: "local", apiBaseUrl: "http://127.0.0.1:8000" };
const api = createApiClient(connection.apiBaseUrl);
vi.mock("./providers", () => ({ useAppServices: () => ({ api, clientFor: () => api, runtime: { mode: "web-browser" } }) }));
vi.mock("./clientConnectionState", () => ({ useClientConnectionState: () => ({ activeConnection: connection, connectionBook: { activeId: connection.id, entries: [connection] } }) }));
vi.mock("@/infra/eventSourceLifecycle", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/eventSourceLifecycle")>(),
  openManagedEventSource: (await import("../../tests/support/mockEventStream")).mockEventStream,
}));

class ProjectionSource extends EventTarget {
  static current: ProjectionSource;
  onopen = null;
  close = vi.fn();
  constructor() { super(); ProjectionSource.current = this; }
  changed() { this.dispatchEvent(new MessageEvent("changed", { data: JSON.stringify({ kind: "changed", families: ["backend"] }) })); }
}

it.each(["allow", "deny"])("delivers a pending device on Records and lets the shell %s it", async (action) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("EventSource", ProjectionSource);
  let requests: DashboardPendingDeviceView[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    if (init?.method === "POST") {
      requests = [];
      return new Response(null, { status: 204 });
    }
    return Response.json(requests);
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.appendChild(container);
  const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><NativeProjectionReconciler><main>Records</main><PairingApprovalDialog /></NativeProjectionReconciler></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(fetch).toHaveBeenCalledOnce(), untilObserved); });
    requests = [{ label: "iPhone · Safari", created_at: "2026-10-28T12:00:00Z", last_seen_at: "2026-10-28T12:00:01Z", pairing_id: "pending-phone", display_code: "AB3K", user_agent: "PhoneBrowser/1", source_address: "203.0.113.8", expires_in_seconds: 600 }];
    await act(async () => ProjectionSource.current.changed());
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('[role="dialog"]')).not.toBeNull(), untilObserved); });
    const dialog = container.querySelector('[role="dialog"]');
    expect(dialog?.querySelector("strong")?.textContent).toBe("iPhone · Safari");
    expect(dialog?.querySelector(".pairing-code")?.textContent).toBe("AB3K");
    expect(dialog?.textContent).toContain("AB3K");
    expect(dialog?.textContent).toContain("PhoneBrowser/1");
    expect(dialog?.textContent).toContain("203.0.113.8");
    const label = t(action === "allow" ? "settings.backendSection.access.allowDevice" : "settings.backendSection.access.denyDevice");
    const button = Array.from(dialog?.querySelectorAll("button") ?? []).find((candidate) => candidate.textContent === label);
    await act(async () => button?.click());
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('[role="dialog"]')).toBeNull(), untilObserved); });
    const mutation = fetch.mock.calls.find(([, init]) => init?.method === "POST");
    expect(String(mutation?.[0])).toBe(`${connection.apiBaseUrl}/ui-api/v1/backend/pairing/pending-phone/${action}`);
    expect(container.querySelector("main")?.textContent).toBe("Records");
  } finally {
    await act(async () => root.unmount()); client.clear(); container.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});
