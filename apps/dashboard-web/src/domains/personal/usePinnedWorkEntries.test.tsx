// @vitest-environment jsdom
import { untilObserved, untilSettled } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { usePinnedWorkEntries } from "./usePinnedWorkEntries";

vi.mock("@/app/workDirectoryPreferences", () => ({ useWorkDirectoryPreferences: () => ({ pins: [{ connectionId: "remote", contextId: "owner" }, { connectionId: "local", contextId: "owner" }, { connectionId: "removed", contextId: "missing" }] }) }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({ connectionBook: { entries: [{ id: "remote", apiBaseUrl: "https://remote.example" }, { id: "local", apiBaseUrl: "http://local.example" }] } }) }));
vi.mock("@/app/providers", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useAppServices: () => ({ clientFor: createApiClient }) };
});

describe("pinned work directory metadata", () => {
  it.each([
    { phase: null, pending: 0, tone: "neutral" },
    { phase: "running", pending: 0, tone: "active" },
    { phase: "waiting", pending: 0, tone: "wait" },
    { phase: "failed", pending: 0, tone: "danger" },
    { phase: "succeeded", pending: 0, tone: "neutral" },
    { phase: "cancelled", pending: 0, tone: "neutral" },
    { phase: "running", pending: 2, tone: "attention" },
  ] as const)("resolves exact pin identity with $phase execution and $pending decisions", async ({ phase, pending, tone }) => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => new Response(JSON.stringify(String(input).endsWith("/personal-context") ? { context_id: "personal", responsible: null } : { observed_at: 1, items: [{
      context_id: "owner", layer: "workspace", parent_context_id: null, title: input.toString().startsWith("https://remote") ? "Remote work" : "Old local title", instructions: input.toString().startsWith("https://remote") ? "Prepare report" : null, lifecycle: input.toString().startsWith("https://remote") ? "open" : null, revision: input.toString().startsWith("https://remote") ? 1 : null,
      latest_inference: phase === null ? null : { phase, admitted_at: 1, context_id: "owner", name: "Recorded execution", inference_id: "run" }, pending_request_count: pending, failed_inference_count: phase === "failed" ? 1 : 0,
      availability: input.toString().startsWith("https://remote") ? "available" : "unavailable",
    }] }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div");
    const root = createRoot(container);
    let observed: ReturnType<typeof usePinnedWorkEntries> = [];
    function Probe() { observed = usePinnedWorkEntries(); return null; }
    await act(async () => root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>));
    await untilSettled(client);
    // The one presented statement, as the conversation header words it; a failed Run adds its recorded cause.
    const expectedLabel = pending > 0 ? t("personal.agentLine.needsYou") : phase === "running" ? t("personal.agentLine.working") : phase === "waiting" ? t("personal.agentLine.waiting") : phase === "failed" ? expect.stringContaining(t("personal.agentLine.failed")) : t("personal.agentLine.idle");
    expect(observed).toEqual([{ connectionId: "remote", contextId: "owner", title: "Remote work", unavailable: false, observedTitle: "Remote work", tone, statusLabel: expectedLabel }, { connectionId: "local", contextId: "owner", title: "Old local title", unavailable: true, observedTitle: "Old local title", tone: "neutral", statusLabel: t("personal.agentStatus.unavailable") }, { connectionId: "removed", contextId: "missing", title: t("personal.unknownWorkSource"), unavailable: true, observedTitle: null, tone: "neutral", statusLabel: t("personal.agentStatus.unavailable") }]);
    expect(fetch.mock.calls.map((call) => String(call[0])).sort()).toEqual(["https://remote.example/ui-api/v1/workspaces", "http://local.example/ui-api/v1/workspaces", "https://remote.example/ui-api/v1/personal-context", "http://local.example/ui-api/v1/personal-context"].sort());
    await act(async () => root.unmount());
    client.clear();
    vi.restoreAllMocks();
  });

  it("excludes each connection's Personal Agent from pinned work and its count", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => new Response(JSON.stringify(String(input).endsWith("/personal-context") ? { context_id: "owner", responsible: null } : { observed_at: 1, items: [] }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div"); const root = createRoot(container);
    let observed: ReturnType<typeof usePinnedWorkEntries> = [];
    function Probe() { observed = usePinnedWorkEntries(); return null; }
    await act(async () => root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(observed.map((entry) => entry.connectionId)).toEqual(["removed"]), untilObserved); });
    await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks();
  });
});
