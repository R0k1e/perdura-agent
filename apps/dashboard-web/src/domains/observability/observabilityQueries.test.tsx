// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { useUsageQuery, useTracesQuery } from "./observabilityQueries";

const reads = vi.hoisted(() => ({ usage: vi.fn(async () => ({ summary: {} })), traces: vi.fn(async () => []) }));
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: { fetch: vi.fn() } }) }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({ activeConnection: { id: "connection-a" } }) }));
vi.mock("@/generated/ui/client", () => ({ dashboardDiagnosticsUsage: reads.usage, dashboardDiagnosticsTraces: reads.traces }));

declare global { var IS_REACT_ACT_ENVIRONMENT: boolean | undefined; }
afterEach(() => { globalThis.IS_REACT_ACT_ENVIRONMENT = false; document.body.replaceChildren(); });

it("reads Usage and Traces for the exact selected owner and separates cached scopes", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  function Reader({ contextId, inferenceId }: { contextId: string | null; inferenceId: string | null }) {
    useUsageQuery({ contextId, inferenceId });
    useTracesQuery({ contextId, inferenceId });
    return null;
  }
  for (const scope of [{ contextId: null, inferenceId: null }, { contextId: "context-a", inferenceId: null }, { contextId: "context-a", inferenceId: "run-a" }]) {
    await act(async () => { root.render(<QueryClientProvider client={client}><Reader {...scope} /></QueryClientProvider>); });
    expect(reads.usage).toHaveBeenLastCalledWith({ context_id: scope.contextId, inference_id: scope.inferenceId }, expect.objectContaining({ signal: expect.any(AbortSignal) }), expect.any(Function));
    expect(reads.traces).toHaveBeenLastCalledWith({ context_id: scope.contextId, inference_id: scope.inferenceId, limit: 20 }, expect.objectContaining({ signal: expect.any(AbortSignal) }), expect.any(Function));
  }
  expect(client.getQueryCache().getAll()).toHaveLength(6);
  await act(async () => root.unmount());
});
