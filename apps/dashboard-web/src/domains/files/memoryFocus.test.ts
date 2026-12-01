import { describe, expect, it } from "vitest";
import { memoryAwareFocus } from "./memoryFocus";

describe("memory links open the real folder", () => {
  it("lands a memory index link in the memory directory and a page link in its folder", () => {
    expect(memoryAwareFocus({ kind: "memory_index" }, ".perdura/memory")).toEqual({ kind: "directory", root: "workspace", path: ".perdura/memory" });
    expect(memoryAwareFocus({ kind: "memory", path: "prefs/report.md" }, "memory")).toEqual({ kind: "directory", root: "workspace", path: "memory/prefs" });
    expect(memoryAwareFocus({ kind: "memory_index" }, null)).toBeNull();
  });
});
