import { describe, expect, it, vi } from "vitest";
import {
  createMutationIntent,
  mutationRequestOptions,
} from "./mutationIntent";

describe("mutation intent", () => {
  it("keeps one immutable identity with its payload across retries", () => {
    vi.spyOn(crypto, "randomUUID").mockReturnValue(
      "00000000-0000-4000-8000-000000000001",
    );

    const intent = createMutationIntent({ value: "Asia/Shanghai" });

    expect(intent).toEqual({
      value: "Asia/Shanghai",
      idempotencyKey: "00000000-0000-4000-8000-000000000001",
    });
    expect(mutationRequestOptions(intent)).toEqual({
      headers: {
        "Idempotency-Key": "00000000-0000-4000-8000-000000000001",
      },
    });
    expect(Object.isFrozen(intent)).toBe(true);
  });
});
