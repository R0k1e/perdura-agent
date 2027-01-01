import { describe, expect, it } from "vitest";
import { formatSpan } from "@/primitives/span";
import { formatMeasuredWallTime } from "./format";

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
