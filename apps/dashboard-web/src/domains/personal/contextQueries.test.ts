import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { contextApplicationsQueryOptions, contextDirectoryQueryOptions, contextResultsQueryOptions } from "./contextQueries";

describe("native Context reads", () => {
  it("isolates application reads by their frozen Run selection", async () => {
    let observedAt = 0;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => new Response(JSON.stringify({ context_id: "owner", cursor: "cursor", observed_at: ++observedAt, items: [] }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const api = createApiClient("https://remote.example");
    const first = contextApplicationsQueryOptions(api, { connectionId: "remote", contextId: "owner", inferenceId: "run-one" });
    const second = contextApplicationsQueryOptions(api, { connectionId: "remote", contextId: "owner", inferenceId: "run-two" });
    const current = contextApplicationsQueryOptions(api, { connectionId: "remote", contextId: "owner", inferenceId: null });
    await client.fetchQuery(first);
    await client.fetchQuery(second);
    await client.fetchQuery(current);
    expect(client.getQueryData(first.queryKey)?.observed_at).toBe(1);
    expect(client.getQueryData(second.queryKey)?.observed_at).toBe(2);
    expect(client.getQueryData(current.queryKey)?.observed_at).toBe(3);
    expect(fetch.mock.calls.map((call) => call[0])).toEqual(["https://remote.example/ui-api/v1/contexts/owner/applications?inference_id=run-one", "https://remote.example/ui-api/v1/contexts/owner/applications?inference_id=run-two", "https://remote.example/ui-api/v1/contexts/owner/applications"]);
    client.clear();
    vi.restoreAllMocks();
  });

  it("reads the selected connection through generated contracts and isolates its cache", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response(JSON.stringify({ items: [], observed_at: 1 }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const options = contextDirectoryQueryOptions(createApiClient("https://remote.example"), "remote");
    expect(await client.fetchQuery(options)).toEqual({ items: [], observed_at: 1, home: [] });
    expect(fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/workspaces");
    expect(client.getQueryData(contextDirectoryQueryOptions(null, "local").queryKey)).toBeUndefined();
    vi.restoreAllMocks();
    client.clear();
  });

  it("keeps unavailable reads distinct from successful empty results", async () => {
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response(JSON.stringify({ detail: "Owner unavailable" }), { status: 503 }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const options = contextResultsQueryOptions(createApiClient("https://remote.example"), { connectionId: "remote", contextId: "owner", inferenceId: null });
    await expect(client.fetchQuery(options)).rejects.toBeDefined();
    expect(client.getQueryData(options.queryKey)).toBeUndefined();
    vi.restoreAllMocks();
    client.clear();
  });
});
