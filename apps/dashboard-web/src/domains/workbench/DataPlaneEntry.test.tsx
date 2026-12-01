// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type {
  AgentDataPlaneVariableOutput,
  DashboardVariableAttributionViewOutput,
  DashboardVariableStepRefViewOutput,
} from "@/generated/ui/schemas";
import { untilObserved } from "@/__tests__/observedUpdate";
import { expectSharedSpan } from "@/__tests__/sharedDuration";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { formatSpan } from "@/primitives/span";
import { VariableDetailInspector } from "./DataPlaneEntry";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

function variable(estimatedBytes: number): AgentDataPlaneVariableOutput {
  return {
    bounded_value_excerpt: "[1, 2, 3]",
    estimated_bytes: estimatedBytes,
    public_path: "result.rows",
    value_type: "list",
  };
}

// Fixed, arbitrary past instants -- never `Date.now()`-relative -- so every
// span this file computes (`removed - created`) is a deterministic number of
// milliseconds regardless of when the suite runs.
const DAY_SECONDS = 86_400;
const EPOCH_BASE = 1_700_000_000;

function stepRef(
  stepIndex: number,
  startedAtOffsetDays: number,
): DashboardVariableStepRefViewOutput {
  return {
    step_id: `step-${stepIndex}`,
    step_seq: stepIndex,
    step_started_at: EPOCH_BASE + startedAtOffsetDays * DAY_SECONDS,
  };
}

function attribution(
  overrides: Partial<DashboardVariableAttributionViewOutput> = {},
): DashboardVariableAttributionViewOutput {
  return {
    public_path: "result.rows",
    created: stepRef(1, 0),
    last_written: stepRef(1, 0),
    write_step_count: 1,
    removed: null,
    read_steps: [],
    ...overrides,
  };
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(() => {
  document.body.innerHTML = "";
});

describe("VariableDetailInspector", () => {
  it("never renders the variable's resident byte size or namespace share, while the Task-level memory note stays", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    act(() => {
      root.render(
        <VariableDetailInspector
          attribution={null}
          memory={{
            oversized_resident_bytes: 1_000_000,
            total_bytes: 204_800,
          }}
          observedStepIndex={3}
          variable={variable(2_400)}
        />,
      );
    });

    // A held-byte figure (e.g. "2.4 KB") gives a reader nothing to act on, so
    // the per-variable Statistics block must not carry one, nor a share
    // percentage or its meter.
    const statisticsBlock = [...container.querySelectorAll(".step-block-label")]
      .find((label) => label.textContent === "Statistics")
      ?.closest(".detail-section-block");
    expect(statisticsBlock).not.toBeUndefined();
    expect(statisticsBlock?.textContent).not.toMatch(/\d+(\.\d+)?\s?(B|KB|MB|GB)/);
    expect(statisticsBlock?.textContent).not.toContain("%");
    expect(container.querySelector(".variable-detail-share-meter")).toBeNull();

    // What the Task holds overall (§VariableMemoryNote) is a different figure
    // and must remain: the resident total, alone on its line.
    const memoryNote = container.querySelector(".data-plane-variable-memory");
    expect(memoryNote).not.toBeNull();
    expect(memoryNote?.children).toHaveLength(1);
    expect(memoryNote?.querySelector(".data-plane-variable-memory-line")?.children).toHaveLength(1);
    expect(container.textContent).toContain("200.0 KB resident");

    act(() => root.unmount());
  });

  it("still marks an oversized variable and states which Step observed it", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    act(() => {
      root.render(
        <VariableDetailInspector
          attribution={null}
          memory={{
            oversized_resident_bytes: 1_000,
            total_bytes: 204_800,
          }}
          observedStepIndex={7}
          variable={variable(2_400)}
        />,
      );
    });

    expect(container.textContent).toContain("Externalization guidance");
    expect(container.textContent).toContain("externalize");
    expect(container.textContent).toContain("Step 8");

    act(() => root.unmount());
  });

  it("renders no empty Statistics heading when neither oversized nor an observed Step applies", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    act(() => {
      root.render(
        <VariableDetailInspector
          attribution={null}
          memory={null}
          observedStepIndex={null}
          variable={variable(10)}
        />,
      );
    });

    expect(container.textContent).not.toContain("Statistics");

    act(() => root.unmount());
  });

  it("renders no Provenance or Read by block when the caller has no Task-wide attribution index", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    act(() => {
      root.render(
        <VariableDetailInspector
          attribution={null}
          memory={null}
          observedStepIndex={null}
          variable={variable(10)}
        />,
      );
    });

    expect(container.textContent).not.toContain("Provenance");
    expect(container.textContent).not.toContain("Read by");

    act(() => root.unmount());
  });

  it("states who wrote a variable and jumps to that Step, and folds older reads behind a disclosure", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const openedSteps: string[] = [];
    const readSteps = Array.from({ length: 8 }, (_unused, index) => stepRef(10 + index, index));

    act(() => {
      root.render(
        <VariableDetailInspector
          attribution={attribution({
            created: stepRef(2, 0),
            last_written: stepRef(9, 3),
            write_step_count: 4,
            read_steps: readSteps,
          })}
          memory={null}
          observedStepIndex={null}
          onOpenStep={(stepId) => openedSteps.push(stepId)}
          variable={variable(10)}
        />,
      );
    });

    expect(container.textContent).toContain("Provenance");
    expect(container.textContent).toContain("Created at Step 3");
    expect(container.textContent).toContain("Last written at Step 10");
    expect(container.textContent).toContain("written 4 times");
    // No removal was recorded, so no fabricated lifespan appears.
    expect(container.textContent).toContain("Still in scope");
    expect(container.textContent).not.toContain("in scope for");

    // The preview keeps the five latest reads in descending order.
    expect(container.textContent).toContain("Read by");
    expect(container.textContent).toContain("8 Steps read this");
    const readsBlock = [...container.querySelectorAll(".step-block-label")]
      .find((label) => label.textContent === "Read by")
      ?.closest(".detail-section-block");
    expect(readsBlock).not.toBeUndefined();
    const recentReads = readsBlock?.querySelector(":scope > .data-plane-entry-provenance");
    expect(recentReads).not.toBeNull();
    expect(recentReads?.textContent).toContain("Step 18");
    expect(recentReads?.textContent).toContain("Step 14");
    expect(recentReads?.textContent).not.toContain("Step 13");

    const openReads = readsBlock?.querySelector<HTMLElement>("details > summary");
    act(() => openReads?.click());
    const olderReads = readsBlock?.querySelector("details[open] .data-plane-entry-provenance");
    expect(olderReads?.querySelectorAll("button")).toHaveLength(3);
    expect(olderReads?.textContent).toContain("Step 11");


    // Every recent-read chip and every provenance chip is a jump to that
    // Step's own id, not its display index.
    const createdChip = [...container.querySelectorAll("button")].find((button) =>
      button.textContent?.includes("Created at Step 3"),
    );
    act(() => {
      createdChip?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(openedSteps).toContain("step-2");

    act(() => root.unmount());
  });

  it("states no recorded read for a variable read-tracking never observed, rather than implying none happened", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    act(() => {
      root.render(
        <VariableDetailInspector
          attribution={attribution({ read_steps: [] })}
          memory={null}
          observedStepIndex={null}
          variable={variable(10)}
        />,
      );
    });

    expect(container.textContent).toContain("No recorded reads");
    // The coverage limit is stated on the heading itself (a tooltip), not
    // buried only in the empty case -- a short list is exactly as incomplete
    // as an empty one.
    const readsHeading = [...container.querySelectorAll(".step-block-label")].find(
      (label) => label.textContent === "Read by",
    );
    expect(readsHeading?.getAttribute("data-tooltip")).toContain("dict.get()");

    act(() => root.unmount());
  });

  it("states removal and the computed in-scope span for a removed variable, without a span for one still in scope", () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    act(() => {
      root.render(
        <VariableDetailInspector
          attribution={attribution({
            created: stepRef(2, 0),
            last_written: stepRef(2, 0),
            write_step_count: 1,
            removed: stepRef(9, 2),
          })}
          memory={null}
          observedStepIndex={null}
          variable={variable(10)}
        />,
      );
    });

    expect(container.textContent).toContain("Removed at Step 10");
    // created day 0, removed day 2 -> exactly 2 days in scope.
    expect(container.textContent).toContain(formatSpan(2 * DAY_SECONDS));
    expect(container.textContent).not.toContain("Still in scope");

    act(() => root.unmount());
  });
});

it.each([Locale.EN, Locale.ZH_CN])("states how long a removed variable was in scope in the shared span format of %s", async (locale) => {
  const initial = getLocale();
  setLocale(locale);
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  try {
    for (const seconds of [0.4, 452]) {
      const removed = { step_id: "step-9", step_seq: 9, step_started_at: EPOCH_BASE + seconds };
      act(() => {
        root.render(<VariableDetailInspector attribution={attribution({ created: stepRef(2, 0), last_written: stepRef(2, 0), removed })} memory={null} observedStepIndex={null} variable={variable(10)} />);
      });
      await vi.waitFor(() => expect(container.querySelector(".variable-attribution-meta")).not.toBeNull(), untilObserved);
      expectSharedSpan(container.querySelector(".variable-attribution-meta")?.textContent ?? "", seconds);
    }
  } finally {
    act(() => root.unmount());
    container.remove();
    setLocale(initial);
  }
});
