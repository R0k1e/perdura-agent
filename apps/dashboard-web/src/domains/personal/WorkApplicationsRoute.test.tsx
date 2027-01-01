// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { WorkApplicationsRoute } from "./WorkApplicationsRoute";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ connectionId: "remote", api: createApiClient("https://remote.example") }) };
});

const application = (id: string, title: string, unavailable: string | null) => ({ context_id: "owner", inference_id: null, id, title, src: `/bridge/v1/contexts/grant/owner/plugins/${id}/ui.html`, content_revision: 3, icon: null, plugin_name: id, plugin_version: "1.0.0", bridge: null, unavailable_reason: unavailable });

async function render(items: readonly ReturnType<typeof application>[], applicationId: string | null, inferenceId: string | null = null) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response(JSON.stringify({ context_id: "owner", cursor: "cursor", observed_at: 1, items }), { headers: { "content-type": "application/json" } }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onNavigate = vi.fn();
  const target = { connectionId: "remote", contextId: "owner", inferenceId };
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><WorkApplicationsRoute target={target} applicationId={applicationId} onNavigate={onNavigate} /></QueryClientProvider>));
  const shown = (condition: () => void) => act(async () => { await vi.waitFor(condition, untilObserved); });
  const close = async () => { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); };
  return { container, onNavigate, target, fetch, shown, close };
}

describe("native Context applications", () => {
  it("renders the first application in place through the shared Frame, reading the exact Run's descriptors", async () => {
    const view = await render([application("reports", "Reports", null)], null, "run-one");
    await view.shown(() => expect(view.container.querySelector(".personal-application-title")?.textContent).toBe("Reports"));
    expect(view.fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/contexts/owner/applications?inference_id=run-one");
    expect(view.container.querySelector("iframe")?.getAttribute("src")).toBe("https://remote.example/bridge/v1/contexts/grant/owner/plugins/reports/ui.html?_perdura_rev=3");
    expect(view.container.querySelector(".personal-application-title")?.textContent).toBe("Reports");
    expect(view.container.querySelector('[aria-haspopup="listbox"]')).toBeNull();
    await view.close();
  });

  it("switches applications with a dropdown and states an unavailable one's reason where it would render", async () => {
    const view = await render([application("reports", "Reports", null), application("charts", "Charts", "Plugin charts is not enabled for this work")], "charts");
    await view.shown(() => expect(view.container.textContent).toContain("Plugin charts is not enabled for this work"));
    expect(view.container.querySelector('[aria-haspopup="listbox"]')).not.toBeNull();
    expect(view.container.querySelector("iframe")).toBeNull();
    expect(view.container.textContent).toContain("Plugin charts is not enabled for this work");
    await view.close();
  });

  it("records the application revision it shows as viewed", async () => {
    const view = await render([application("reports", "Reports", null)], null);
    await view.shown(() => expect(view.fetch.mock.calls.some(([input]) => String(input).endsWith("/contexts/owner/seen"))).toBe(true));
    const seen = view.fetch.mock.calls.find(([input]) => String(input).endsWith("/contexts/owner/seen"));
    expect(JSON.parse(String(seen?.[1]?.body))).toEqual({ kind: "application", subject: "reports", version: 3 });
    await view.close();
  });

  it("offers New application on a live Context, including when it has none yet", async () => {
    const view = await render([], null);
    await view.shown(() => expect(view.container.querySelector(".surface-empty-state button")).not.toBeNull());
    expect(view.container.querySelector(".surface-empty-state")).not.toBeNull();
    const create = view.container.querySelector<HTMLButtonElement>(".surface-empty-state button");
    await act(async () => create?.click());
    expect(document.querySelector("[role=dialog]")).not.toBeNull();
    await view.close();
  });
});
