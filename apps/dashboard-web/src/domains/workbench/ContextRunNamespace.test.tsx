// @vitest-environment jsdom
import { untilSettled } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ContextRunNamespace } from "./ContextRunNamespace";
vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ api: createApiClient("https://remote.example") }) };
});
vi.mock("./StepObservationSection", () => ({ StepObservationSection: ({ onOpenHandle, onOpenVariable }: { onOpenHandle: (path: string) => void; onOpenVariable: (path: string) => void }) => <><button onClick={() => onOpenHandle("mailbox")}>Handle</button><button onClick={() => onOpenVariable("report")}>Variable</button></> }));
afterEach(() => vi.restoreAllMocks());
describe("Run namespace observation", () => {
  it("reads only the server-selected observed Step and keeps that frozen owner for each detail", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const step = { context_id: "actual-context", run_id: "actual-run", step_id: "older-observed-step" };
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response(JSON.stringify({ ...step, availability: "available", step_seq: 3, data_plane_sections: [], full_context: [], memory_root: null, model_id: null, operation_id: null, operation_outcome: null, operation_phase: null, parser_version: null, unavailable_reason: null }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const onNavigate = vi.fn(); const container = document.createElement("div"); const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><ContextRunNamespace connectionId="remote" step={step} onNavigate={onNavigate} /></QueryClientProvider>));
    await untilSettled(client);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/contexts/actual-context/runs/actual-run/steps/older-observed-step/full-context");
    await act(async () => container.querySelectorAll("button")[0]?.click());
    expect(onNavigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: step.context_id, runId: step.run_id }, "records", { kind: "handle", stepId: step.step_id, publicPath: "mailbox" });
    await act(async () => container.querySelectorAll("button")[1]?.click());
    expect(onNavigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: step.context_id, runId: step.run_id }, "records", { kind: "variable", stepId: step.step_id, publicPath: "report" });
    await act(async () => root.unmount()); client.clear();
  });
});
