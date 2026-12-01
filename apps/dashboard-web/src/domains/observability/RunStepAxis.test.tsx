// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { StepChannel, RunStepAxis } from "./RunStepAxis";
import type { RunObservabilityViewOutput } from "@/generated/ui/schemas";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

type ObservedStep = RunObservabilityViewOutput["steps"][number];

function textSize(characters: number, characterDelta = 0) {
  return {
    current: { characters, utf8_bytes: characters },
    character_delta: characterDelta,
    utf8_byte_delta: characterDelta,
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
      static_prompt: textSize(100, 10),
      data_plane: textSize(200, 20),
      retained_history: textSize(300, 30),
      current_mailbox: textSize(40, 4),
      provider_messages: textSize(640, 64),
    },
    namespace: null,
    mailbox: null,
    usage: {
      provider: "anthropic",
      model_name: "claude",
      input_tokens: 900,
      cached_input_tokens: 600,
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

describe("RunStepAxis rendered details", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = false;
    document.body.replaceChildren();
  });

  it("gives every Step bar and marker the shared readable detail surface", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const failedStep = step({
      step_id: "step-2",
      step_seq: 1,
      usage: { ...step().usage!, realized_cache_hit: false, stable_prefix_fingerprint: "fp-b" },
      terminal: { kind: "failed", error_summary: "Report access denied" },
      tools: { call_count: 1, succeeded_count: 0, failed_count: 1, by_name: [] },
      diagnostics: [
        {
          diagnostic_id: "diag-1",
          severity: "warning",
          code: "inference.retry",
          occurred_at: 1,
          summary: "retrying",
        },
      ],
    });

    await act(async () => {
      root.render(
        <RunStepAxis
          channel={StepChannel.CONTEXT}
          focusedStepIdx={null}
          onSelectChannel={() => undefined}
          onSelectStep={() => undefined}
          steps={[step(), failedStep]}
        />,
      );
    });

    const bands = container.querySelectorAll<SVGRectElement>(".observability-axis-band");
    expect(bands).toHaveLength(2);
    expect(bands[1]?.getAttribute("data-tooltip")).toContain("Step 2");
    expect(bands[1]?.getAttribute("data-tooltip")).toContain("Report access denied");
    expect(bands[1]?.getAttribute("aria-label")).toContain("Step 2");

    const markers = container.querySelectorAll<HTMLElement>(".observability-marker");
    expect(markers.length).toBeGreaterThan(0);
    expect(markers[0]?.getAttribute("data-tooltip")).toBeTruthy();
    expect(markers[0]?.getAttribute("aria-label")).toBeTruthy();

    await act(async () => root.unmount());
  });
});
