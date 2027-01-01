import { describe, expect, it } from "vitest";
import { codeRunNumber } from "./codeRunNumber";

describe("codeRunNumber", () => {
  it("counts a conversation's CodeRuns from one", () => {
    expect([0, 1, 41].map(codeRunNumber)).toEqual([1, 2, 42]);
  });
});
