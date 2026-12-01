import { describe, expect, it } from "vitest";
import { serializeQueryParams } from "./queryParams";

describe("serializeQueryParams", () => {
  it("omits nullish absence and preserves falsey values", () => {
    const serialized = serializeQueryParams({
      disabled: false,
      empty: "",
      nullable: null,
      omitted: undefined,
      zero: 0,
    });

    expect(serialized).toBe("disabled=false&empty=&zero=0");
  });

  it("preserves repeated-value order and omits nullish members", () => {
    const serialized = serializeQueryParams({
      surface: ["tool", null, "provider", undefined, "ui"],
    });

    expect(new URLSearchParams(serialized).getAll("surface")).toEqual([
      "tool",
      "provider",
      "ui",
    ]);
  });

  it("encodes values exactly once without mutating the input", () => {
    const values = {
      cursor: "a/b c+d",
      enabled: true,
    } as const;
    const before = structuredClone(values);

    const serialized = serializeQueryParams(values);

    expect(serialized).toBe("cursor=a%2Fb+c%2Bd&enabled=true");
    expect(values).toEqual(before);
  });
});
