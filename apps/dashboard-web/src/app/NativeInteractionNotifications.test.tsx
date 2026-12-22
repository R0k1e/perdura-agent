// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act, StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { NativeInteractionNotifications } from "./NativeInteractionNotifications";
import { useContextAttentionQuery } from "@/domains/personal/contextQueries";

const ports = vi.hoisted(() => ({ send: vi.fn(async () => false), play: vi.fn(async () => undefined), dispose: vi.fn(async () => undefined), report: vi.fn(), createSound: vi.fn() }));
vi.mock("@/infra/notifications/platformInteractionNotifications", () => ({ createInteractionPopupPort: () => ({ send: ports.send }), createInteractionSoundPort: () => { ports.createSound(); return { play: ports.play, dispose: ports.dispose }; } }));
vi.mock("./providers", () => ({ useAppServices: () => ({ runtime: { mode: "web-browser" } }) }));
vi.mock("./noticeStore", () => ({ useNoticeStore: () => ({ pushFailureNotice: ports.report }) }));
afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });

it.each([1, 257])("reconciles %i real pending-request reads and an alert once per connection and honors canonical preferences", async (count) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const requests: string[] = [];
  const attention = { failed_inferences: [], observed_at: 1, pending_requests: Array.from({ length: count }, (_, index) => ({ context_id: "opaque-context", channel_id: "explicit-channel", message_id: `decision-${index}`, title: "Approve publication", description: "Publish package", asked_at: index + 1 })), alerts: [{ context_id: "opaque-context", channel_id: "explicit-channel", message_id: "alert", excerpt: "Training loss diverged", occurred_at: 1 }], sources: [], submissions: [] };
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input); requests.push(url);
    if (url.endsWith("/attention")) return Response.json(attention);
    if (url.endsWith("/workspaces")) return Response.json({ items: [] });
    if (url.endsWith("/settings/instance")) return Response.json({ scope: "instance", surfaces: [], fields: ["popup", "sound"].map((effect) => ({ key: `notifications.interaction_${effect}_enabled`, control_kind: "boolean", editable: true, effective_value: effect === "popup", inherited_from: "instance", secret: false, section: "general", supported_scopes: ["instance"] })) });
    throw new Error(`Unexpected API ${url}`);
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const api = createApiClient("https://native");
  function Observation() { const query = useContextAttentionQuery(api, "one"); return <output>{query.data?.observed_at}</output>; }
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(async () => { root.render(<StrictMode><QueryClientProvider client={client}><NativeInteractionNotifications api={api} connectionId="one" /><Observation /></QueryClientProvider></StrictMode>); });
  await act(async () => { await vi.waitFor(() => expect(ports.send).toHaveBeenCalledTimes(count + 1), untilObserved); });
  const conversation = { connectionId: "one", contextId: "opaque-context", channelId: "explicit-channel" };
  expect(ports.send.mock.calls).toEqual(Array.from({ length: count + 1 }, () => [expect.any(String), expect.any(String), false, conversation]));
  expect(ports.play).not.toHaveBeenCalled();
  expect(container.querySelector("output")?.textContent).toBe("1");
  attention.observed_at += 1;
  await act(async () => { await client.invalidateQueries({ queryKey: queryKeys.contextAttention("one") }); });
  await act(async () => { await vi.waitFor(() => expect(container.querySelector("output")?.textContent).toBe("2"), untilObserved); });
  expect(ports.send).toHaveBeenCalledTimes(count + 1);
  expect(new Set(requests)).toEqual(new Set([
    "https://native/ui-api/v1/attention", "https://native/ui-api/v1/settings/instance", "https://native/ui-api/v1/workspaces",
  ]));
  await act(async () => root.unmount());
  expect(ports.createSound).toHaveBeenCalledTimes(2);
  expect(ports.dispose).toHaveBeenCalledTimes(2);
  client.clear();
});
