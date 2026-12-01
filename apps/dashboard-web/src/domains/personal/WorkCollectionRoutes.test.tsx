// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { WorkDirectoryRoute } from "./WorkCollectionRoutes";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ connectionId: "remote", api: createApiClient("https://remote.example") }) };
});

describe("native work collection routes", () => {
  it.each(["pending", "error"])("keeps work hidden while Personal identity is %s", async (state) => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
      if (String(input).endsWith("/personal-context")) {
        if (state === "pending") return await new Promise<Response>(() => undefined);
        return new Response("Identity unavailable", { status: 503 });
      }
      return new Response(JSON.stringify({ observed_at: 1, items: [{ context_id: "personal", availability: "available", title: "Personal seed", goal: "", lifecycle: "open", layer: "workspace", parent_context_id: null, revision: 1 }] }), { headers: { "content-type": "application/json" } });
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div"); const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><WorkDirectoryRoute connectionId="remote" onNavigate={vi.fn()} /></QueryClientProvider>));
    // A pending identity never answers: the wait is for its read to be sent, or for the stated failure.
    await act(async () => { await vi.waitFor(() => expect(fetch.mock.calls.some(([input]) => String(input).endsWith("/personal-context"))).toBe(true), untilObserved); });
    if (state === "error") await act(async () => { await vi.waitFor(() => expect(container.querySelector('[role="alert"]')).not.toBeNull(), untilObserved); });
    expect(container.querySelectorAll(".personal-work-card")).toHaveLength(0);
    await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks();
  });
});
