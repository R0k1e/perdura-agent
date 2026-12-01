import { describe, expect, it } from "vitest";
import { isWorkItemId } from "./workItemId";

describe("isWorkItemId", () => {
  it("recognizes a value carrying the work kind prefix", () => {
    expect(isWorkItemId("work:default-greeting:247c6e4f2103c3e95a6a")).toBe(true);
  });

  it("rejects a value without the work kind prefix", () => {
    expect(isWorkItemId("work-1")).toBe(false);
  });

  it("rejects an unrelated string that merely contains the substring", () => {
    expect(isWorkItemId("session-work:1")).toBe(false);
  });
});
