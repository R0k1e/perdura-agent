// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { untilObserved } from "@/__tests__/observedUpdate";
import type { FailedModelCallsViewOutput, UsageViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { UsagePanel } from "./UsagePanel";

const usage = vi.hoisted(() => ({ view: undefined as unknown }));
vi.mock("./observabilityQueries", () => ({
  useUsageQuery: () => ({ status: "success", data: usage.view, error: null, isError: false, isPending: false, isSuccess: true, isFetching: false }),
}));

function viewWith(failed: FailedModelCallsViewOutput): UsageViewOutput {
  return {
    summary: {
      model_call_count: 5, unmeasured_call_count: failed.unmeasured_call_count, failed_calls: failed,
      cache_hit_count: 0, cache_hit_rate: 0, includes_subscription: false,
      total_input_tokens: 120, total_cached_input_tokens: 0, total_cache_write_input_tokens: 0,
      total_uncached_input_tokens: 120, total_output_tokens: 17, total_cost: 0.154, cost_basis: "estimated",
    },
    history: [],
    by_model: [],
    unstable_prefixes: [],
  };
}

const noFailure: FailedModelCallsViewOutput = {
  call_count: 0, unmeasured_call_count: 0, input_tokens: 0, cached_input_tokens: 0,
  cache_write_input_tokens: 0, output_tokens: 0, total_cost: null, cost_basis: "none", by_reason: [],
};

describe("UsagePanel failed calls", () => {
  let container: HTMLDivElement;
  let root: ReturnType<typeof createRoot>;
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  async function show(view: UsageViewOutput) {
    usage.view = view;
    await act(async () => root.render(
      <QueryClientProvider client={new QueryClient()}>
        <UsagePanel scope={{ contextId: null, inferenceId: null }} />
      </QueryClientProvider>,
    ));
    const summary = container.querySelector("summary, button");
    await act(async () => (summary as HTMLElement).click());
    await vi.waitFor(() => expect(container.textContent).toContain(t("observability.usage.byModelTitle")), untilObserved);
    return container.querySelector(`section[aria-label="${t("observability.usage.failedTitle")}"]`);
  }

  it("states the count, spend and recorded reasons of the calls that gave no answer", async () => {
    const section = await show(viewWith({
      ...noFailure, call_count: 3, unmeasured_call_count: 2, input_tokens: 100, output_tokens: 7,
      total_cost: 0.114, cost_basis: "estimated",
      by_reason: [{ reason: "transport_failed", call_count: 2 }, { reason: null, call_count: 1 }],
    }));
    const text = section?.textContent;
    expect(text).toContain("$0.1140");
    expect(text).toContain(`${t("observability.usage.failedUnmeasured")}2`);
    expect(text).toContain(t("observability.usage.failedReason.transport_failed"));
    expect(text).toContain(t("observability.usage.failedReason.unknown"));
  });

  it("claims no cost when no failed call was measured", async () => {
    const section = await show(viewWith({
      ...noFailure, call_count: 1, unmeasured_call_count: 1, by_reason: [{ reason: "timeout", call_count: 1 }],
    }));
    expect(section?.textContent).not.toContain("$");
    expect(section?.textContent).not.toContain(t("observability.usage.costUnknown"));
  });

  it("shows the known cost with how many calls it leaves out", async () => {
    const view = viewWith({ ...noFailure, call_count: 1, unmeasured_call_count: 1, by_reason: [{ reason: "interrupted", call_count: 1 }] });
    const spent = { total_cost: 0, cost_basis: "none", measured_cost: { total_cost: 0.154, cost_basis: "estimated", includes_subscription: false } } as const;
    await show({
      ...view,
      summary: { ...view.summary, ...spent },
      by_model: [{ ...view.summary, ...spent, provider: "openai", model_name: "priced" }],
    });
    const excluded = t("observability.usage.costWithoutUnmeasured", { count: 1 });
    // The summary line, the cost figure and the model row.
    expect(container.textContent?.split("$0.1540")).toHaveLength(4);
    expect(container.textContent?.split(excluded)).toHaveLength(4);
    expect(container.textContent).not.toContain(t("observability.usage.costUnknown"));
  });

  it("shows no failed part when every call answered", async () => {
    expect(await show(viewWith(noFailure))).toBeNull();
  });
});
