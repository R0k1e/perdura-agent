import { describe, expect, it } from "vitest";
import {
  providerMessageCharacterCount,
} from "@/primitives/ProviderMessageContent";

describe("providerMessageCharacterCount", () => {
  it("counts a plain string by Unicode code point", () => {
    expect(providerMessageCharacterCount("😀a")).toBe(2);
  });

  it("counts a block tuple's text by Unicode code point", () => {
    expect(providerMessageCharacterCount([{ type: "text", text: "😀a" }])).toBe(2);
  });

  it("sums every text block and ignores media blocks", () => {
    const content = [
      { type: "text", text: "😀" },
      { type: "media_ref", sha256: "abc", media_type: "image/png" },
      { type: "text", text: "ab" },
    ];
    expect(providerMessageCharacterCount(content)).toBe(3);
  });

  it("reports zero for content carrying no text block", () => {
    expect(
      providerMessageCharacterCount([
        { type: "media_ref", sha256: "abc", media_type: "image/png" },
      ]),
    ).toBe(0);
  });
});
