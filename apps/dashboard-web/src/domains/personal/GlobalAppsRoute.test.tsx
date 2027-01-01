// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { GlobalAppsRoute } from "./GlobalAppsRoute";
import type { DashboardApplicationListViewOutput, DashboardContextApplicationViewOutput } from "@/generated/ui/schemas";
const navigate = vi.hoisted(() => vi.fn());
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openApp: navigate }) }));
vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ connectionId: "remote", api: createApiClient("https://remote.example") }) };
});

const app = (context_id: string, name: string): DashboardContextApplicationViewOutput => ({ unseen: false, context_id, inference_id: null, id: `context:${context_id}:plugin:${name}`, title: name, src: `/bridge/v1/contexts/token/${context_id}/plugins/${name}/dashboard/index.html`, content_revision: 1, icon: null, plugin_name: name, plugin_version: "1.0.0", bridge: null, unavailable_reason: null });
const source = (context_id: string, title: string | null, availability: "available" | "unavailable" = "available") => ({ waits_only_for_reply: false, context_id, parent_context_id: "personal", layer: "workspace" as const, title, instructions: null, lifecycle: availability === "available" ? "open" as const : null, revision: availability === "available" ? 1 : null, availability, cursor: null });

async function render(view: DashboardApplicationListViewOutput) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => new Response(JSON.stringify(view), { headers: { "content-type": "application/json" } }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><GlobalAppsRoute /></QueryClientProvider>));
  return { container, fetch, unmount: async () => { await act(async () => root.unmount()); client.clear(); } };
}

afterEach(() => { vi.restoreAllMocks(); navigate.mockReset(); });

it("lists each app with its workspace and opens it as its own page", async () => {
  const page = await render({ observed_at: 1, items: [app("w1", "tracker"), app("w2", "board")], sources: [source("w1", "Habits"), source("w2", "Planning")] });
  try {
    await act(async () => { await vi.waitFor(() => expect(page.container.querySelectorAll(".personal-submission-row")).toHaveLength(2), untilObserved); });
    const rows = [...page.container.querySelectorAll(".personal-submission-row")];
    expect(rows.map((row) => [row.querySelector("strong")?.textContent, row.querySelector(".personal-submission-source")?.textContent])).toEqual([["tracker", "Habits"], ["board", "Planning"]]);
    await act(async () => rows[1]?.querySelector("button")?.click());
    expect(navigate).toHaveBeenCalledWith({ connectionId: "remote", contextId: "w2", inferenceId: null }, "context:w2:plugin:board");
    expect(page.fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/applications");
    expect(page.container.querySelector('[role="status"]')).toBeNull();
  } finally { await page.unmount(); }
});

it("states the empty list and an unreadable workspace as incomplete", async () => {
  const page = await render({ observed_at: 1, items: [], sources: [source("w1", "Habits"), source("gone", null, "unavailable")] });
  try {
    await act(async () => { await vi.waitFor(() => expect(page.container.querySelector(".surface-empty-state")).not.toBeNull(), untilObserved); });
    expect(page.container.querySelectorAll(".personal-submission-row")).toHaveLength(0);
    expect(page.container.querySelector('[role="status"]')).not.toBeNull();
  } finally { await page.unmount(); }
});
