import { describe, expect, it } from "vitest";
import { shortId } from "./shortId";

describe("shortId", () => {
  it("returns a value at the threshold length unchanged", () => {
    expect(shortId("abcdefghijkl")).toBe("abcdefghijkl"); // 12 characters
  });

  it("returns a short value unchanged", () => {
    expect(shortId("task-root")).toBe("task-root");
  });

  it("abbreviates the first value over the threshold", () => {
    expect(shortId("abcdefghijklm")).toBe("abcdef…jklm"); // 13 characters
  });

  it("abbreviates a long hash to head + single ellipsis + tail", () => {
    const result = shortId("760ac7369ad33a075093c471");
    expect(result).toBe("760ac7…c471");
    expect(result.split("…")).toHaveLength(2);
  });

  it("keeps six head and four tail characters", () => {
    expect(shortId("0123456789abcdef")).toBe("012345…cdef");
  });
});
