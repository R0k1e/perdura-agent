// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { ContextDetailLayer } from "@/domains/personal/ContextDetailLayer";
import { t } from "@/infra/i18n/t";
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: createApiClient("https://events") }) }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ focusContext: vi.fn(), goBack: vi.fn(), hasReturnableFocus: () => false }) }));

it("replaces the event summary with cancellation confirmation in one dialog layer", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const app = document.createElement("div"); const background = document.createElement("div"); const layer = document.createElement("div"); layer.id = "dialog-layer-root"; app.append(background, layer); document.body.append(app);
  const root = createRoot(background); const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => Response.json(String(input).includes("/activity") ? [] : [{ owner_context_id: "owner", event_id: "timer", origin: "agent", registered_at: 100, status: "active", source_runtime: "ready", fire_count: 0, next_fire_at: 200, action: { name: "review_report", code: "async def review_report(event):\n    pass" }, notify: "on_failure", source: { kind: "timer", schedule: "every", seconds: 60, max_fires: 2 } }]));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextDetailLayer target={{ connectionId: "local", contextId: "owner", inferenceId: null }} page="records" focus={{ kind: "event", eventId: "timer", activityId: null }} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(layer.textContent).toContain("review_report"), untilObserved); });
    const cancel = Array.from(layer.querySelectorAll<HTMLButtonElement>("button")).find((button) => button.textContent === t("events.row.stopTrigger"));
    await act(async () => cancel?.click());
    expect(layer.querySelectorAll('[role="dialog"]')).toHaveLength(1);
    expect(layer.textContent).toContain(t("events.row.cancelConfirmPrompt"));
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); app.remove(); }
});
