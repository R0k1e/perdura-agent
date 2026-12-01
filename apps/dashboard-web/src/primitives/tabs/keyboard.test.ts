import { describe, expect, it } from "vitest";
import { nextTabIndex } from "./keyboard";

describe("nextTabIndex", () => {
  it("moves horizontally with arrow keys and wraps", () => {
    expect(nextTabIndex("ArrowRight", 0, 3, "horizontal")).toBe(1);
    expect(nextTabIndex("ArrowLeft", 0, 3, "horizontal")).toBe(2);
    expect(nextTabIndex("ArrowRight", 2, 3, "horizontal")).toBe(0);
  });

  it("moves vertically with arrow keys and wraps", () => {
    expect(nextTabIndex("ArrowDown", 0, 3, "vertical")).toBe(1);
    expect(nextTabIndex("ArrowUp", 0, 3, "vertical")).toBe(2);
    expect(nextTabIndex("ArrowDown", 2, 3, "vertical")).toBe(0);
  });

  it("handles home and end", () => {
    expect(nextTabIndex("Home", 2, 4, "horizontal")).toBe(0);
    expect(nextTabIndex("End", 1, 4, "vertical")).toBe(3);
  });

  it("returns null for unrelated keys", () => {
    expect(nextTabIndex("Enter", 1, 4, "horizontal")).toBeNull();
  });
});
