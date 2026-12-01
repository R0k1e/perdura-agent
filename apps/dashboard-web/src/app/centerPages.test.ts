import { describe, expect, it } from "vitest";
import { builtinCenterPages, resolveBuiltinCenterPage } from "./centerPages";

describe("native product destinations", () => {
  it("resolves each declared product destination through one page map", () => {
    for (const center of ["home", "work", "settings", "receipts"] as const) expect(resolveBuiltinCenterPage(center)).toBe(builtinCenterPages[center]);
  });
  it("opens setup over Home", () => {
    expect(resolveBuiltinCenterPage("setup")).toBe(builtinCenterPages.home);
  });
});
