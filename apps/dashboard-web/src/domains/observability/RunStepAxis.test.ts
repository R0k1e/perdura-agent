import { describe, expect, it } from "vitest";
import { StepChannel, StepMarker, buildStepAxis } from "./RunStepAxis";
import type { RunObservabilityViewOutput } from "@/generated/ui/schemas";

type ObservedStep = RunObservabilityViewOutput["steps"][number];

function textSize(characters: number) {
  return {
    current: { characters, utf8_bytes: characters },
    character_delta: 0,
    utf8_byte_delta: 0,
  };
}

function step(overrides: Partial<ObservedStep> = {}): ObservedStep {
  return {
    context_id: "context-1",
    run_id: "run-1",
    step_id: "step-1",
    step_seq: 0,
    terminal: { kind: "completed" },
    context: {
      static_prompt: textSize(100),
      data_plane: textSize(200),
      retained_history: textSize(300),
      current_mailbox: textSize(40),
      provider_messages: textSize(640),
    },
    namespace: null,
    mailbox: null,
    usage: {
      provider: "anthropic",
      model_name: "claude",
      input_tokens: 900,
      cached_input_tokens: 600,
      cache_write_input_tokens: 0,
      uncached_input_tokens: 300,
      output_tokens: 120,
      cache_hit_rate: 0.66,
      realized_cache_hit: true,
      total_cost: 0,
      cost_basis: "none",
      stable_prefix_fingerprint: "fp-a",
    },
    tools: { call_count: 0, succeeded_count: 0, failed_count: 0, by_name: [] },
    timing: { prepare_ms: 10, inference_ms: 200, execution_ms: 40, decision_ms: 5 },
    resources: {},
    telemetry: { retained: false },
    diagnostics: [],
    warning_count: 0,
    error_count: 0,
    ...overrides,
  };
}

describe("buildStepAxis", () => {
  it("reads every channel against the same Step", () => {
    const steps = [step({ step_id: "a", step_seq: 0 }), step({ step_id: "b", step_seq: 1 })];
    for (const channel of Object.values(StepChannel)) {
      expect(buildStepAxis(steps, channel).map((column) => column.stepIdx)).toEqual([
        0, 1,
      ]);
    }
  });

  it("leaves a gap rather than a zero where usage was never recorded", () => {
    const columns = buildStepAxis(
      [step({ usage: null, terminal: { kind: "failed" } })],
      StepChannel.TOKENS,
    );
    expect(columns[0].segments).toBeNull();
    expect(columns[0].total).toBeNull();
  });

  it("stacks the recorded context parts and totals them", () => {
    const columns = buildStepAxis([step()], StepChannel.CONTEXT);
    expect(columns[0].segments?.map((segment) => segment.key)).toEqual([
      "static_prompt",
      "data_plane",
      "retained_history",
      "current_mailbox",
      "provider_messages",
    ]);
    expect(columns[0].total).toBe(1280);
  });

  it("keeps only the phases whose duration was recorded", () => {
    const columns = buildStepAxis(
      [step({ timing: { prepare_ms: 10, inference_ms: null, execution_ms: 40 } })],
      StepChannel.DURATION,
    );
    expect(columns[0].segments?.map((segment) => segment.key)).toEqual([
      "prepare",
      "execution",
    ]);
  });

  it("marks a prefix change only where a previous fingerprint exists to differ from", () => {
    const first = step({ step_id: "a", step_seq: 0 });
    const second = step({
      step_id: "b",
      step_seq: 1,
      usage: { ...step().usage!, stable_prefix_fingerprint: "fp-b", realized_cache_hit: false },
    });
    const columns = buildStepAxis([first, second], StepChannel.TOKENS);
    expect(columns[0].markers).toEqual([]);
    expect(columns[1].markers).toEqual([
      StepMarker.PREFIX_CHANGED,
      StepMarker.CACHE_MISSED,
    ]);
  });

  it("marks a failed Step, a failed Tool call, and a recorded diagnostic", () => {
    const columns = buildStepAxis(
      [
        step({
          terminal: { kind: "failed", error_summary: "boom" },
          tools: { call_count: 1, succeeded_count: 0, failed_count: 1, by_name: [] },
          diagnostics: [
            {
              diagnostic_id: "d1",
              severity: "warning",
              code: "inference.retry",
              occurred_at: 1,
              summary: "retrying",
            },
          ],
        }),
      ],
      StepChannel.TOKENS,
    );
    expect(columns[0].markers).toEqual([
      StepMarker.TOOL_FAILED,
      StepMarker.STEP_FAILED,
      StepMarker.DIAGNOSED,
    ]);
  });
});
