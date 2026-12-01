// @vitest-environment jsdom
import { untilSettled } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { RecordedMessageHistory } from "./RecordedMessageHistory";
vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ api: createApiClient("https://remote.example") }) };
});
afterEach(() => vi.restoreAllMocks());
describe("recorded Message history", () => {
  it("loads canonical Context pages with their exact cursor and retains the full stored evidence", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const record = { batch_index: 0, batch_size: 1, caused_by: null, command_fingerprint: "fingerprint", command_id: "cmd", command_name: "configure", data: { exact: "payload" }, message_id: "opaque-message", message_name: "context.configured", occurred_at: 1, owner_id: "owner", position: 7, reply_to: null, schema_version: 1, scope: "context", source: { kind: "runtime", component_id: "host", content_authority: "runtime" as const } };
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => new Response(JSON.stringify(String(input).includes("after_position=7") ? { records: [], next_after_position: null } : { records: [record], next_after_position: 7 }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div"); const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><RecordedMessageHistory connectionId="remote" contextId="owner" /></QueryClientProvider>));
    await untilSettled(client);
    expect(fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/contexts/owner/history/messages?after_position=0&limit=50");
    expect(container.querySelector("summary")?.textContent).toContain("opaque-message");
    expect(container.querySelector("pre")?.textContent).toContain('"exact": "payload"');
    const more = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Load more records");
    await act(async () => more?.click());
    await untilSettled(client);
    expect(fetch.mock.calls[1]?.[0]).toBe("https://remote.example/ui-api/v1/contexts/owner/history/messages?after_position=7&limit=50");
    await act(async () => root.unmount()); client.clear();
  });
  it("uses the explicit Instance endpoint when no Context is selected", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response(JSON.stringify({ records: [], next_after_position: null }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div"); const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><RecordedMessageHistory connectionId="remote" contextId={null} /></QueryClientProvider>));
    await untilSettled(client);
    expect(fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/instance/history/messages?after_position=0&limit=50");
    expect(container.textContent).toContain("No messages were recorded.");
    await act(async () => root.unmount()); client.clear();
  });
});
