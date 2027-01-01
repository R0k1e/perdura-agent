// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { createApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { inferenceLabels } from "@/domains/workbench/inferenceParts";
import { RunDetailPanel } from "./RunDetailPanel";
import { ContextDetailPanel } from "./ContextDetailPanel";

const openContext = vi.hoisted(() => vi.fn());
vi.mock("@/app/useWorkspaceNavigation", () => ({
  useWorkspaceNavigation: () => ({ openContext }),
}));
vi.mock("@/app/providers", () => ({
  useAppServices: () => ({ api: createApiClient("https://obs.example") }),
}));
vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({ activeConnection: { id: "local" } }),
}));

afterEach(() => {
  vi.restoreAllMocks();
  openContext.mockClear();
  document.body.innerHTML = "";
});

const usage = {
  model_call_count: 2,
  unmeasured_call_count: 0,
  input_tokens: 9_999,
  cached_input_tokens: 4_000,
  cache_write_input_tokens: 0,
  uncached_input_tokens: 5_999,
  output_tokens: 777,
  cache_hit_count: 2,
  cache_hit_rate: 0.4,
  total_cost: 0.1234,
  cost_basis: "estimated" as const,
  includes_subscription: false,
};

describe("RunDetailPanel and ContextDetailPanel", () => {
  it("renders server totals without summing turn bars and opens the clicked turn's CodeRun", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.spyOn(globalThis, "fetch").mockImplementation(
      createDashboardTestFetch(
        vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
          const url = new URL(String(input));
          if (url.pathname.endsWith("/inferences/inf-1/observability")) {
            return Response.json({
              summary: {
                context_id: "ctx-1",
                inference_id: "inf-1",
                status: "succeeded",
                admitted_at: 100,
                usage,
                operations: { call_count: 1, succeeded_count: 1, failed_count: 0, by_name: [] },
                compute_ms: 1_900,
                model_ms: 1_200,
                code_ms: 700,
                code_run_count: 1,
                failed_code_run_count: 0,
                warning_count: 0,
                error_count: 0,
              },
              diagnostics: [],
              // Intentionally different per-turn numbers to prove totals come from server summary, not browser summation.
              turns: [
                {
                  turn: 0,
                  status: "succeeded",
                  input_tokens: 100,
                  cached_input_tokens: 50,
                  uncached_input_tokens: 50,
                  output_tokens: 20,
                  model_ms: 200,
                  code_ms: 300,
                  code_run_id: "r_open00000001",
                  code_run_number: 0,
                  code_run_title: "Run check",
                  operation_count: 1,
                  failed_operation_count: 0,
                  sections: { tail: 75, current: 100, future: 3 },
                  section_changes: { tail: -5, current: 15 },
                },
              ],
              total_turns: 1,
              next_after: null,
            });
          }
          if (url.pathname.endsWith("/code-runs")) {
            return Response.json({ context_id: "ctx-1", inference_id: "inf-1", items: [], total: 0, next_after: null });
          }
          if (url.pathname.endsWith("/diagnostics/attention")) {
            return Response.json([]);
          }
          return Response.json({});
        }),
      ),
    );

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <RunDetailPanel
            contextId="ctx-1"
            inferenceId="inf-1"
            onSelectAttention={vi.fn()}
            runName="Check ledger"
          />
        </QueryClientProvider>,
      );
    });

    await vi.waitFor(() => {
      expect(container.querySelector(".observability-axis-band")).not.toBeNull();
    }, untilObserved);

    // Totals reflect server summary (9,999 -> 10.0K, 4.0K, 777, $0.1234, 1.2s, 700ms), not turn sum (100).
    const totalsText = container.querySelector(".observability-totals-grid")?.textContent ?? "";
    expect(totalsText).toContain("10.0K");
    expect(totalsText).toContain("4.0K");
    expect(totalsText).toContain("777");
    expect(totalsText).toContain("$0.1234");
    expect(totalsText).toContain("1.2s");
    expect(totalsText).toContain("700ms");

    const band = container.querySelector<SVGRectElement>(".observability-axis-band");
    await act(async () => {
      band?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    const names = [...container.querySelectorAll("dt")].map(term => term.textContent);
    expect(names).not.toContain("tail");
    expect(names).not.toContain("current");
    expect(names).toContain("future");
    expect(container.textContent).toContain(`${t("workbench.codeRun.characters", { count: 75 })} (-5)`);
    expect(container.textContent).toContain(`${t("workbench.codeRun.characters", { count: 100 })} (+15)`);
    expect(openContext).toHaveBeenCalledWith(
      { connectionId: "local", contextId: "ctx-1", inferenceId: "inf-1" },
      "records",
      { kind: "code_run", codeRunId: "r_open00000001" },
    );

    await act(async () => {
      root.unmount();
    });
    client.clear();
  });

  it("shows the Context inference chart, namespace variables/Handles, and opens an Inference on click", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.spyOn(globalThis, "fetch").mockImplementation(
      createDashboardTestFetch(
        vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
          const url = new URL(String(input));
          if (url.pathname.endsWith("/contexts/ctx-1/observability")) {
            const later = url.searchParams.has("after");
            const first = {
              context_id: "ctx-1",
              inference_id: "inf-1",
              status: "succeeded",
              admitted_at: 100,
              usage,
              operations: { call_count: 1, succeeded_count: 1, failed_count: 0, by_name: [] },
              compute_ms: 1_900,
              model_ms: 1_200,
              code_ms: 700,
              code_run_count: 1,
              failed_code_run_count: 0,
              warning_count: 0,
              error_count: 0,
            };
            return Response.json({
              context_id: "ctx-1",
              inference_count: 3,
              code_run_count: 1,
              failed_inference_count: 1,
              failed_code_run_count: 0,
              usage,
              operations: { call_count: 1, succeeded_count: 1, failed_count: 0, by_name: [] },
              model_ms: 1_200,
              code_ms: 700,
              warning_count: 0,
              error_count: 0,
              state_bytes: { bytes: 1024, sampled_at: "2026-12-25T00:00:00Z" },
              subtree_state_bytes: { bytes: 1024, sampled_at: "2026-12-25T00:00:00Z" },
              subtree_context_count: 1,
              inferences: later ? [
                { ...first, inference_id: "maintenance", admitted_at: 200, usage: { ...usage, input_tokens: 5_000 } },
                { ...first, inference_id: "inf-2", admitted_at: 300, status: "failed", usage: { ...usage, input_tokens: 8_000 } },
              ] : [first],
              next_after: later ? null : 100,
            });
          }
          if (url.pathname.endsWith("/contexts/ctx-1/namespace")) {
            return Response.json({
              context_id: "ctx-1",
              cursor: "1",
              observed_at: 100,
              left_by: null,
              total_bytes: 64,
              oversized_resident_bytes: 1_000_000,
              variables: [
                {
                  name: "ledger_total",
                  type_label: "int",
                  excerpt: "42",
                  estimated_bytes: 64,
                  oversized: false,
                  saved: true,
                },
              ],
              functions: [],
              handles: [
                {
                  name: "open_work",
                  type_label: "WorkItemHandle",
                  lifecycle: "durable_control",
                  states: "present",
                  reference: "present",
                  identity: { work_item_id: "w_abc" },
                  details: { goal: "Audit Q4", phase: "active" },
                  since: 1_700_000_000,
                  open: true,
                },
              ],
            });
          }
          if (url.pathname.endsWith("/diagnostics/attention")) {
            return Response.json([]);
          }
          if (url.pathname.endsWith("/contexts/ctx-1")) {
            return Response.json({
              context_id: "ctx-1",
              layer: "workspace",
              parent_context_id: null,
              title: "Finance",
              instructions: "Audit Q4",
              lifecycle: "open",
              revision: 1,
              cursor: "1",
              observed_at: 100,
              application_count: 0,
              responsible: null,
            });
          }
          return Response.json({});
        }),
      ),
    );

    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const onSelectRun = vi.fn();
    const continued = { context_id: "ctx-1", inference_id: "inf-2", name: "Check ledger", phase: "failed" as const, admitted_at: 300, first_inference_id: "inf-1" };
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <WorkspaceShellStoreProvider>
            <ContextDetailPanel
              contextId="ctx-1"
              onSelectAttention={vi.fn()}
              onSelectRun={onSelectRun}
              runLabels={inferenceLabels([
                continued,
                { context_id: "ctx-1", inference_id: "maintenance", name: "Check ledger", phase: "succeeded", maintenance: true, admitted_at: 200 },
                { context_id: "ctx-1", inference_id: "inf-1", name: "Check ledger", phase: "succeeded", admitted_at: 100 },
              ])}
            />
          </WorkspaceShellStoreProvider>
        </QueryClientProvider>,
      );
    });

    await vi.waitFor(() => {
      expect(container.textContent).toContain("ledger_total");
      expect(container.textContent).toContain("open_work");
      expect(container.querySelector(".observability-axis-band")).not.toBeNull();
    }, untilObserved);

    expect(container.textContent).toContain(t("observability.contextDetail.namespaceTitle"));
    const band = container.querySelector<SVGRectElement>(".observability-axis-band");
    await act(async () => {
      band?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(onSelectRun).toHaveBeenCalledWith("inf-1");
    const firstLabel = band?.getAttribute("aria-label");
    await act(async () => container.querySelector<HTMLButtonElement>(".observability-axis-paging button")?.click());
    await vi.waitFor(() => {
      expect(container.querySelectorAll(".observability-axis-band")).toHaveLength(3);
    }, untilObserved);
    const bands = [...container.querySelectorAll(".observability-axis-band")];
    expect(bands[0]?.getAttribute("aria-label")).toBe(firstLabel);
    expect(firstLabel).toContain("Part 1 of 2");
    expect(bands[1]?.getAttribute("aria-label")).toContain(t("personal.activityLine.trigger.maintenance"));
    expect(bands[2]?.getAttribute("aria-label")).toContain("Part 2 of 2");
    const rows = [...container.querySelectorAll<HTMLElement>(".observability-run-row")];
    const first = rows.find(row => row.textContent?.includes("Part 1 of 2"));
    const last = rows.find(row => row.textContent?.includes("Part 2 of 2"));
    expect(first?.textContent).toContain("10.0K / 777");
    expect(last?.textContent).toContain("8.0K / 777");
    await act(async () => last?.click());
    expect(onSelectRun).toHaveBeenLastCalledWith("inf-2");

    await act(async () => {
      root.unmount();
    });
    client.clear();
  });
});
