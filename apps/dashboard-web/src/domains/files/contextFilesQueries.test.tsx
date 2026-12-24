// @vitest-environment jsdom
import { untilSettled } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { useContextFileTree } from "./contextFilesQueries";

describe("native Files HTTP boundary", () => {
  it("reads an explicit frozen execution root without translating its owner", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response(JSON.stringify({ context_id: "owner", inference_id: "frozen", cursor: "cursor", observed_at: 1, nodes: [] }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const api = createApiClient("https://remote.example");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function Probe() {
      const query = useContextFileTree(api, { connectionId: "remote", contextId: "owner", inferenceId: "frozen" }, { root: "user", path: "papers" });
      return <span>{query.isSuccess ? query.data.inference_id : "reading"}</span>;
    }
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>));
    await untilSettled(client);
    const url = new URL(String(fetch.mock.calls[0]?.[0]));
    expect(url.pathname).toBe("/ui-api/v1/contexts/owner/inferences/frozen/files/tree");
    expect(Object.fromEntries(url.searchParams)).toEqual({ root: "user", path: "papers" });
    expect(container.textContent).toBe("frozen");
    await act(async () => root.unmount());
    client.clear();
    vi.restoreAllMocks();
  });

});
