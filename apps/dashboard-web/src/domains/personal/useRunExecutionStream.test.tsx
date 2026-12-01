// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
vi.mock("@/infra/eventSourceLifecycle", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/eventSourceLifecycle")>(),
  openManagedEventSource: (await import("../../../tests/support/mockEventStream")).mockEventStream,
}));

import { createApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { useRunExecutionStream } from "./useRunExecutionStream";

class ExecutionSource extends EventTarget {
  static instances: ExecutionSource[] = [];
  onopen: (() => void) | null = null;
  close = vi.fn();
  constructor(readonly url: string) { super(); ExecutionSource.instances.push(this); }
  emit(event: object, kind = "step_started") { this.dispatchEvent(new MessageEvent(kind, { data: JSON.stringify(event) })); }
}
afterEach(() => vi.unstubAllGlobals());

describe("Run execution stream", () => {
  it("keeps exact owner boundaries, refreshes its Run and closes when navigating", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    ExecutionSource.instances = [];
    vi.stubGlobal("EventSource", ExecutionSource);
    const api = createApiClient("https://remote.example");
    const client = new QueryClient();
    const key = queryKeys.contextRun("remote", "context", "run");
    const sibling = queryKeys.contextRun("remote", "context", "sibling");
    client.setQueryData(key, { version: 1 });
    client.setQueryData(sibling, { version: 1 });
    function Host({ runId }: { runId: string }) {
      const event = useRunExecutionStream(api, { connectionId: "remote", contextId: "context", runId });
      return <output>{event?.step_id ?? ""}</output>;
    }
    const container = document.createElement("div");
    const root = createRoot(container);
    const render = (runId: string) => root.render(<QueryClientProvider client={client}><Host runId={runId} /></QueryClientProvider>);
    await act(async () => render("run"));
    const stream = ExecutionSource.instances[0];
    expect(stream.url).toBe("https://remote.example/ui-api/v1/contexts/context/runs/run/execution/events");
    await act(async () => stream.emit({ context_id: "other", run_id: "run", cursor: "1", kind: "step_started", step_id: "foreign" }));
    expect(container.textContent).toBe("");
    expect(client.getQueryState(key)?.isInvalidated).toBe(false);
    await act(async () => stream.emit({ context_id: "context", run_id: "run", cursor: "2", kind: "step_started", step_id: "exact" }));
    expect(container.textContent).toBe("exact");
    expect(client.getQueryState(key)?.isInvalidated).toBe(true);
    expect(client.getQueryState(sibling)?.isInvalidated).toBe(false);
    await act(async () => render("sibling"));
    expect(container.textContent).toBe("");
    expect(stream.close).toHaveBeenCalledOnce();
    await act(async () => root.unmount());
    expect(ExecutionSource.instances[1].close).toHaveBeenCalledOnce();
    client.clear();
  });
});
