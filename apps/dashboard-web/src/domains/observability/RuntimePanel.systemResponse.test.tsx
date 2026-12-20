// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { expect, it } from "vitest";
import { dashboardDiagnosticsSystem } from "@/generated/ui/client";
import type { RuntimeStatsViewOutput } from "@/generated/ui/schemas";
import { RuntimePanel } from "./RuntimePanel";

function stats(): RuntimeStatsViewOutput {
  return {
    contexts: { open: 0, closed: 0, total: 0 },
    process: {
      agents_rss_bytes: 0,
      cpu_percent: 0,
      pid: 1,
      rss_bytes: 0,
      system_total_bytes: 0,
      vms_bytes: 0,
    },
    process_boundary: {
      degradation_code: null,
      isolation_released: false,
      mode: "workspace-write",
      guarantees: [],
      kind: "seatbelt",
      file_enforcement: "strict",
    },
    code_runs: { running: 0, settled_today: 0, total: 0 },
    inferences: { running: 0, suspended: 0, total: 0 },
    startup: { duration_ns: 0, phases: [] },
    storage: {
      state_bytes: { bytes: 0, sampled_at: "2026-08-10T09:00:00Z", unavailable_reason: null },
      cache_roots: [],
      shared_task_environment_bytes: { bytes: 0, sampled_at: "2026-08-10T09:00:00Z", unavailable_reason: null },
    },
    timestamp: "2026-08-10T09:00:00Z",
    uptime_seconds: 10,
  };
}

it("renders a successful system response through the real generated parser and query", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const reading = stats();
  const apiFetch: typeof fetch = async () => Response.json(reading);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Reader() {
    const system = useQuery({ queryKey: ["system"], queryFn: () => dashboardDiagnosticsSystem(undefined, apiFetch) });
    const health = useQuery({ queryKey: ["health"], queryFn: async () => ({ status: "ok" as const, profile: "quick" as const, items: [] }) });
    return <RuntimePanel statsQuery={system} healthQuery={health} />;
  }
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><Reader /></QueryClientProvider>));
  await act(async () => { await client.ensureQueryData({ queryKey: ["system"], queryFn: () => dashboardDiagnosticsSystem(undefined, apiFetch) }); });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  expect(container.querySelectorAll(".metric-grid").length).toBe(2);
  expect(container.querySelectorAll(".metric").length).toBeGreaterThan(5);
  await act(async () => root.unmount());
  client.clear();
});
