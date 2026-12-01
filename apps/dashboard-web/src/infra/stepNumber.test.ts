import { describe, expect, it } from "vitest";
import { stepNumber } from "./stepNumber";

describe("stepNumber", () => {
  it("counts a conversation's Steps from one", () => {
    expect([0, 1, 41].map(stepNumber)).toEqual([1, 2, 42]);
  });
});
