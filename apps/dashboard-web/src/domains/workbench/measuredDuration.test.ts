import { describe, expect, it } from "vitest";
import { formatSpan } from "@/primitives/span";
import {
  formatMeasuredWallTime,
  measuredStepDurationMs,
} from "./format";

describe("measuredStepDurationMs", () => {
  it("sums the measured parts of a step", () => {
    expect(measuredStepDurationMs({ inference_ms: 2500, exec_ms: 1200 })).toBe(3700);
  });

  it("reports nothing when the runtime measured neither part", () => {
    expect(measuredStepDurationMs({ inference_ms: null, exec_ms: null })).toBeNull();
    expect(measuredStepDurationMs({})).toBeNull();
  });

  it("keeps a measured part when the other is absent", () => {
    expect(measuredStepDurationMs({ inference_ms: 2500, exec_ms: null })).toBe(2500);
    expect(measuredStepDurationMs({ inference_ms: null, exec_ms: 900 })).toBe(900);
  });

  it("keeps a genuine zero distinct from an absent measurement", () => {
    expect(measuredStepDurationMs({ inference_ms: 0, exec_ms: 0 })).toBe(0);
  });
});

describe("formatMeasuredWallTime", () => {
  it("renders an explicit dash when nothing was measured", () => {
    expect(formatMeasuredWallTime(null)).toBe("—");
  });

  it("reads a measured instant as under a second, never as zero or as unmeasured", () => {
    expect(formatMeasuredWallTime(0)).toBe(formatSpan(0.5));
    expect(formatMeasuredWallTime(0)).not.toBe(formatMeasuredWallTime(null));
  });

  it("renders measured durations through the shared span format", () => {
    expect(formatMeasuredWallTime(3700)).toBe(formatSpan(3.7));
    expect(formatMeasuredWallTime(125_000)).toBe(formatSpan(125));
  });
});
