// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { RunStepDiagnostics } from "./RunStepDiagnostics";
import type { RunObservabilityViewOutput } from "@/generated/ui/schemas";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

type ObservedStep = RunObservabilityViewOutput["steps"][number];

function textSize(characters: number, characterDelta: number) {
  return {
    current: { characters, utf8_bytes: characters },
    character_delta: characterDelta,
    utf8_byte_delta: characterDelta,
  };
}

const diagnosticStep: ObservedStep = {
  context_id: "context-1",
  run_id: "run-1",
  step_id: "step-1",
  step_seq: 0,
  terminal: {
    kind: "failed",
    error_category: "inference.failed",
    error_summary: "Report access denied",
    error_location: "reports/summary.md",
  },
  context: {
    static_prompt: textSize(900, 0),
    data_plane: textSize(1200, 100),
    retained_history: textSize(2000, 700),
    current_mailbox: textSize(600, 200),
    provider_messages: textSize(350, 50),
  },
  namespace: {
    available: true,
    functions: { count: 1, count_delta: 0, rendered_size: textSize(90, 0) },
    handles: { count: 2, count_delta: 0, rendered_size: textSize(240, 0) },
    variables: { count: 3, count_delta: 1, rendered_size: textSize(180, 20) },
  },
  mailbox: {
    structured_sections_available: true,
    message_count: 2,
    source_message_count: 2,
    meta: textSize(80, 10),
    data: textSize(340, 20),
    guide: textSize(120, 0),
    total: textSize(540, 30),
  },
  usage: null,
  tools: {
    call_count: 1,
    succeeded_count: 0,
    failed_count: 1,
    by_name: [
      {
        name: "file.show",
        call_count: 1,
        succeeded_count: 0,
        failed_count: 1,
        total_duration_ms: 41,
        mean_duration_ms: 41,
        p95_duration_ms: 41,
      },
    ],
  },
  timing: { prepare_ms: null, inference_ms: null, execution_ms: 41, decision_ms: null },
  resources: {},
  telemetry: { retained: false },
  diagnostics: [
    {
      diagnostic_id: "diag-1",
      severity: "error",
      code: "inference.failed",
      occurred_at: 1,
      summary: "Report access denied",
    },
  ],
  warning_count: 0,
  error_count: 1,
};

describe("RunStepDiagnostics", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = false;
    document.body.replaceChildren();
  });

  it("shows context, namespace, mailbox, and failure facts from one Step", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);

    await act(async () => root.render(<RunStepDiagnostics step={diagnosticStep} />));

    expect(container.textContent).toContain("Prompt context");
    expect(container.textContent).toContain("Provider messages");
    expect(container.textContent).toContain("900 chars");
    expect(container.textContent).toContain("+100 chars");
    expect(container.textContent).toContain("Variables");
    expect(container.textContent).toContain("3");
    expect(container.textContent).toContain("180 chars");
    expect(container.textContent).toContain("Handles");
    expect(container.textContent).toContain("2");
    expect(container.textContent).toContain("240 chars");
    expect(container.textContent).toContain("Mailbox");
    expect(container.textContent).toContain("2 messages");
    expect(container.textContent).toContain("Meta");
    expect(container.textContent).toContain("80 chars");
    expect(container.textContent).toContain("Data");
    expect(container.textContent).toContain("340 chars");
    expect(container.textContent).toContain("Guide");
    expect(container.textContent).toContain("120 chars");
    expect(container.textContent).toContain("inference.failed");
    expect(container.textContent).toContain("reports/summary.md");

    await act(async () => root.unmount());
  });

  it("shows provider and delay when a diagnostic carries them", async () => {
    const step: ObservedStep = {
      ...diagnosticStep,
      diagnostics: [
        {
          diagnostic_id: "diag-provider-delay",
          severity: "warning",
          code: "inference.retry",
          occurred_at: 2,
          summary: "retrying model=gpt-5 attempt=1/3",
          provider: "anthropic",
          delay_ms: 250,
        },
      ],
    };
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);

    await act(async () => root.render(<RunStepDiagnostics step={step} />));

    expect(container.textContent).toContain("provider Anthropic Messages");
    expect(container.textContent).toContain("delay 250 ms");
    expect(container.textContent).not.toContain("undefined");

    await act(async () => root.unmount());
  });

  it("renders unchanged for a diagnostic with no provider or delay (inference.retry_exhausted)", async () => {
    const step: ObservedStep = {
      ...diagnosticStep,
      diagnostics: [
        {
          diagnostic_id: "diag-retry-exhausted",
          severity: "error",
          code: "inference.retry_exhausted",
          occurred_at: 3,
          summary: "exhausted retries for model=gpt-5",
        },
      ],
    };
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);

    await act(async () => root.render(<RunStepDiagnostics step={step} />));

    expect(container.textContent).toContain("error · inference.retry_exhausted: exhausted retries for model=gpt-5");
    expect(container.textContent).not.toContain("undefined");
    expect(container.textContent).not.toContain("· provider");
    expect(container.textContent).not.toContain("· delay");

    await act(async () => root.unmount());
  });
});
