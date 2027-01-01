import { describe, expect, it } from "vitest";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";
import { rankContexts } from "./ContextsRailPane";
import { rankRuns } from "./ContextDetailPanel";
import type {
  DashboardAttentionListResponseOutput,
  InferenceObservabilitySummaryViewOutput,
} from "@/generated/ui/schemas";

function group(
  contextId: string | null,
  inferenceId: string | null,
  occurrences: number,
): DashboardAttentionListResponseOutput[number] {
  return {
    context_id: contextId,
    inference_id: inferenceId,
    kind: "code_run_error",
    severity: "error",
    subject: `${inferenceId}-boom`,
    summary: "boom",
    superseded: false,
    occurrence_count: occurrences,
    first_occurred_at: 1,
    last_occurred_at: 2,
    latest_code_run_number: 0,
  };
}

function context(contextId: string): DashboardContextDirectoryItemViewOutput {
  return { waits_only_for_reply: false, layer: "workspace", availability: "available", context_id: contextId, title: contextId, instructions: "", lifecycle: "open", parent_context_id: null, revision: 1, pending_request_count: 0, failed_inference_count: 0 };
}

function runSummary(
  inferenceId: string,
  overrides: Partial<InferenceObservabilitySummaryViewOutput> = {},
): InferenceObservabilitySummaryViewOutput {
  return {
    context_id: "context-1",
    inference_id: inferenceId,
    status: "succeeded",
    failed_code_run_count: 0,
    warning_count: 0,
    error_count: 0,
    usage: {
    input_tokens: 0,
    cached_input_tokens: 0,
    cache_write_input_tokens: 0,
    model_call_count: 0,
    unmeasured_call_count: 0,
    uncached_input_tokens: 0,
      output_tokens: 0,
      cache_hit_count: 0,
      cache_hit_rate: 0,
      total_cost: 0,
      cost_basis: "none",
      includes_subscription: false,
    },
    code_run_count: 0,
    operations: { call_count: 0, succeeded_count: 0, failed_count: 0, by_name: [] },
    ...overrides,
  };
}

describe("attention ranking", () => {
  it("puts the Context with open attention first without the reader sorting", () => {
    const ranked = rankContexts(
      [context("quiet"), context("failing"), context("also-quiet")],
      [group("failing", "run-1", 2)],
    );
    expect(ranked.map((entry) => entry.context_id)).toEqual([
      "failing",
      "quiet",
      "also-quiet",
    ]);
  });

  it("ignores a group that named no Context when ordering the rail", () => {
    const ranked = rankContexts([context("a"), context("b")], [group(null, null, 5)]);
    expect(ranked.map((entry) => entry.context_id)).toEqual(["a", "b"]);
  });

  it("ranks Runs by open attention, then by recorded failures", () => {
    const ranked = rankRuns(
      [
        runSummary("quiet"),
        runSummary("failed-code-runs", { failed_code_run_count: 2 }),
        runSummary("attended"),
      ],
      [group("context-1", "attended", 1)],
    );
    expect(ranked.map((entry) => entry.inference_id)).toEqual([
      "attended",
      "failed-code-runs",
      "quiet",
    ]);
  });
});
