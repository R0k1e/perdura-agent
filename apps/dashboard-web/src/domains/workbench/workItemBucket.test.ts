import { describe, expect, it } from "vitest";
import { workItemBucket } from "./workItemBucket";

describe("workItemBucket", () => {
  it("returns null for a phase outside the closed vocabulary", () => {
    expect(workItemBucket("archived")).toBeNull();
  });
});
