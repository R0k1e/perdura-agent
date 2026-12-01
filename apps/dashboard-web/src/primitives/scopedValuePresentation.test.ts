import { describe, expect, it } from "vitest";
import { presentScopedValue } from "./scopedValuePresentation";

describe("presentScopedValue", () => {
  it("marks a builtin effective value as the default", () => {
    expect(
      presentScopedValue({
        effectiveValue: "Asia/Singapore",
        inheritedFrom: "builtin",
        localValue: null,
      }),
    ).toEqual({
      inherited: true,
      text: "Asia/Singapore (default)",
    });
  });

  it("marks a parent-scope effective value as inherited", () => {
    expect(
      presentScopedValue({
        effectiveValue: "Asia/Singapore",
        inheritedFrom: "instance",
        localValue: null,
      }),
    ).toEqual({
      inherited: true,
      text: "Asia/Singapore (inherit)",
    });
  });

  it("does not add a source marker to a local value", () => {
    expect(
      presentScopedValue({
        effectiveValue: "Asia/Singapore",
        inheritedFrom: "builtin",
        localValue: "Asia/Tokyo",
      }),
    ).toEqual({
      inherited: false,
      text: "Asia/Tokyo",
    });
  });
});
