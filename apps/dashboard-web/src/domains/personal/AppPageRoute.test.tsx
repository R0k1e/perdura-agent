// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { messageDashboardSnapshot } from "@/domains/chat/messageDashboardLinks";
import { AppPageRoute } from "./AppPageRoute";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ connectionId: "remote", api: createApiClient("https://remote.example") }) };
});

it("lands a link to a removed app on the app page's unavailable state", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fetch = vi.fn<typeof globalThis.fetch>(async (input) => {
    const url = String(input);
    if (url.includes("/applications")) return Response.json({ context_id: "ws1", cursor: "cursor", observed_at: 1, items: [] });
    return new Response(null, { status: 404 });
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const place = messageDashboardSnapshot({ kind: "application", contextId: "ws1", pluginName: "notes" }, "remote");
  useWorkspaceStore.setState({ activeCenterKind: place.center, selectedContextTarget: place.contextTarget, contextFocus: place.contextFocus });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><AppPageRoute /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".surface-empty-state")).not.toBeNull(), untilObserved); });
    expect(fetch.mock.calls.some(([input]) => String(input).endsWith("/ui-api/v1/contexts/ws1/applications"))).toBe(true);
    expect(container.querySelector("iframe")).toBeNull();
    expect(container.querySelector("[role=alert]")).toBeNull();
  } finally {
    await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks();
  }
});
