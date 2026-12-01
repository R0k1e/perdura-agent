import { describe, expect, it } from "vitest";
import {
  providerMessageCharacterCount,
  providerMessageMediaBlockCount,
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

describe("providerMessageMediaBlockCount", () => {
  it("reports no media for a plain string", () => {
    expect(providerMessageMediaBlockCount("😀a")).toBe(0);
  });

  it("counts only the blocks that are not text", () => {
    const content = [
      { type: "text", text: "before" },
      { type: "media_ref", sha256: "abc", media_type: "image/png" },
      { type: "media_ref", sha256: "def", media_type: "application/pdf" },
    ];
    expect(providerMessageMediaBlockCount(content)).toBe(2);
  });
});
