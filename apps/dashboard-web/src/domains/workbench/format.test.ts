import { describe, expect, it } from "vitest";
import { codeRunDurationMs, codeRunTone, isFailedCodeRun } from "./format";

describe("codeRunTone", () => {
  it.each([
    ["queued", "neutral"],
    ["running", "active"],
    ["succeeded", "done"],
    ["failed", "danger"],
    ["cancelled", "neutral"],
    ["interrupted", "neutral"],
    ["needs_decision", "wait"],
    ["unreadable", "neutral"],
  ] as const)("shows a %s CodeRun in the %s tone", (status, tone) => {
    expect(codeRunTone(status)).toBe(tone);
    expect(isFailedCodeRun(status)).toBe(tone === "danger");
  });
});

describe("codeRunDurationMs", () => {
  it("sums the measured parts of a CodeRun", () => {
    expect(codeRunDurationMs({ inference_ms: 2500, execution_ms: 1200 })).toBe(3700);
  });

  it("reports nothing when the runtime measured neither part", () => {
    expect(codeRunDurationMs({ inference_ms: null, execution_ms: null })).toBeNull();
  });

  it("keeps a measured part when the other is absent", () => {
    expect(codeRunDurationMs({ inference_ms: 2500, execution_ms: null })).toBe(2500);
    expect(codeRunDurationMs({ inference_ms: null, execution_ms: 900 })).toBe(900);
  });

  it("keeps a genuine zero distinct from an absent measurement", () => {
    expect(codeRunDurationMs({ inference_ms: 0, execution_ms: 0 })).toBe(0);
  });
});
