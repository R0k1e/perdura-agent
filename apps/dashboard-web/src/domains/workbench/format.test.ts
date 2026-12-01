import { describe, expect, it } from "vitest";
import { isFailedStepStatus, statusTone, stepDotTone } from "./format";

describe("statusTone", () => {
  it("maps suspended status to wait tone", () => {
    expect(statusTone("suspended")).toBe("wait");
  });
});

describe("stepDotTone", () => {
  // Every status _step_view can emit resolves to exactly one tone; a running step
  // (active) is distinct from a completed-ok step (done).
  it.each([
    ["active", "active"],
    ["completed", "done"],
    ["failed", "danger"],
    ["normal", "done"],
    ["finish", "done"],
    ["suspended", "wait"],
    ["error", "danger"],
    ["crash", "danger"],
    ["interrupted", "neutral"],
    ["unknown_exit", "neutral"],
  ])("maps step status %s to %s tone", (status, tone) => {
    expect(stepDotTone(status)).toBe(tone);
  });

  it("keeps the running step visually distinct from a completed-ok step", () => {
    expect(stepDotTone("active")).not.toBe(stepDotTone("normal"));
  });

  it("is case-insensitive on the backend status literal", () => {
    expect(stepDotTone("ACTIVE")).toBe("active");
  });

  it("falls back to neutral for an unrecognized status", () => {
    expect(stepDotTone("something-else")).toBe("neutral");
  });

  it("uses the same failed classification for the progress filter and detail marker", () => {
    expect(isFailedStepStatus("failed")).toBe(true);
    expect(stepDotTone("failed")).toBe("danger");
  });
});
