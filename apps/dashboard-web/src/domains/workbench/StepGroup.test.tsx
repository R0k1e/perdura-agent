// @vitest-environment jsdom

import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { StepGroupHead, stepGroupStatus } from "./StepGroup";

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

function OwnedStepGroupHead({ status }: { status: "ok" | "bad" }) {
  const [open, setOpen] = useState(false);
  return (
    <StepGroupHead
      count={2}
      metaText="0.2s · 09:00"
      onToggle={() => setOpen((current) => !current)}
      open={open}
      status={status}
    />
  );
}

describe("stepGroupStatus", () => {
  it("is bad the instant any Step in the run failed", () => {
    expect(stepGroupStatus(true)).toBe("bad");
    expect(stepGroupStatus(false)).toBe("ok");
  });
});

describe("StepGroupHead", () => {
  it("states the count, meta and aggregate status on its header, collapsed", () => {
    act(() => {
      root.render(<StepGroupHead count={3} metaText="0.5s · 11:45" onToggle={() => {}} open={false} status="ok" />);
    });
    const head = container.querySelector<HTMLButtonElement>(".step-group-head");
    if (head === null) {
      throw new Error("Expected a step-group-head control.");
    }
    expect(head.getAttribute("aria-expanded")).toBe("false");
    expect(head.querySelector(".step-group-title")?.textContent).toBe("Execution · 3 steps");
    expect(head.querySelector(".step-group-meta")?.textContent).toBe("0.5s · 11:45");
    expect(head.querySelector(".step-group-status")?.className).toContain("is-ok");
    expect(head.querySelector(".step-group-status")?.textContent).toBe("✓");
  });

  it("asks to open on a click of its own header row, and states a failed status as bad/✗", () => {
    act(() => {
      root.render(<OwnedStepGroupHead status="bad" />);
    });
    const head = container.querySelector<HTMLButtonElement>(".step-group-head");
    if (head === null) {
      throw new Error("Expected a step-group-head control.");
    }
    expect(head.querySelector(".step-group-status")?.className).toContain("is-bad");
    expect(head.querySelector(".step-group-status")?.textContent).toBe("✗");
    act(() => {
      head.click();
    });
    expect(head.getAttribute("aria-expanded")).toBe("true");
    expect(container.querySelector(".step-group")?.classList.contains("is-open")).toBe(true);
  });

  it("merges a caller's own class onto step-group without replacing it", () => {
    act(() => {
      root.render(
        <StepGroupHead
          className="flow-step-cluster"
          count={1}
          metaText=""
          onToggle={() => {}}
          open={false}
          status="ok"
        />,
      );
    });
    const group = container.querySelector(".step-group");
    expect(group?.classList.contains("flow-step-cluster")).toBe(true);
  });
});
