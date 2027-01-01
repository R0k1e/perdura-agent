// @vitest-environment jsdom
import { untilSettled } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { ContextExportAccess } from "./ContextExportAccess";

const connection = vi.hoisted(() => ({ available: true }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: connection.available ? createApiClient("https://remote.example") : null }) }));
vi.mock("./ResourceAccess", () => ({ ResourceAccess: ({ resource }: { resource: { kind: string; export: { label: string; export_id: string } } }) => <p data-export={resource.export.export_id}>{resource.export.label} access</p> }));
let root: Root | undefined;
let client: QueryClient | undefined;
afterEach(async () => {
  await act(async () => root?.unmount());
  client?.clear();
  document.body.replaceChildren();
  vi.unstubAllGlobals();
  connection.available = true;
});

async function render(inferenceId: string | null = null, resourceId = "report-file") {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const entry = { context_id: "source", export_id: "quarterly-report", resource_id: "report-file", version: "version-1", content_digest: "a".repeat(64), label: "Quarterly report" };
  const fetch = vi.fn(async (_input: RequestInfo | URL) => Response.json({ context_id: "source", exports: [entry], references: [] }));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client = queryClient;
  const container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  const open = vi.fn();
  await act(async () => root?.render(<QueryClientProvider client={queryClient}><ContextExportAccess target={{ connectionId: "remote", contextId: "source", inferenceId }} resourceId={resourceId} /></QueryClientProvider>));
  await untilSettled(queryClient);
  return { container, fetch, open };
}

describe("Materials published resources", () => {
  it("opens sharing for the real source-owned publication returned by the selected connection", async () => {
    const { container, fetch } = await render();
    expect(fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/contexts/source/exports");
    expect(container.querySelector('[data-export="quarterly-report"]')?.textContent).toBe("Quarterly report access");
  });

  it("keeps frozen Run materials separate from live publications", async () => {
    const { container, fetch } = await render("frozen");
    expect(container.querySelector('[role="status"]')?.textContent ?? container.textContent).toBeTruthy();
    expect(fetch).toHaveBeenCalledTimes(0);
  });
  it("states that the selected connection is unavailable without fetching or loading forever", async () => {
    connection.available = false;
    const { container, fetch } = await render();
    expect(container.querySelector('[role="status"]')?.textContent).toBeTruthy();
    expect(fetch).toHaveBeenCalledTimes(0);
  });

});
