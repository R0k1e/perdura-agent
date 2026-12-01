import { describe, expect, it } from "vitest";
import { formatByteSize } from "@/primitives/byteSize";

describe("formatByteSize", () => {
  it("keeps byte counts whole below one kibibyte", () => {
    expect(formatByteSize(0)).toBe("0 B");
    expect(formatByteSize(1)).toBe("1 B");
    expect(formatByteSize(542)).toBe("542 B");
    expect(formatByteSize(1023)).toBe("1023 B");
  });

  it("switches unit at each binary boundary", () => {
    expect(formatByteSize(1024)).toBe("1.0 KB");
    expect(formatByteSize(1024 * 1024 - 1)).toBe("1024.0 KB");
    expect(formatByteSize(1024 * 1024)).toBe("1.0 MB");
    expect(formatByteSize(1024 * 1024 * 1024)).toBe("1.0 GB");
  });

  it("renders real package member sizes at one decimal", () => {
    // Sizes taken from the llm_wiki builtin package.
    expect(formatByteSize(1500)).toBe("1.5 KB");
    expect(formatByteSize(30249)).toBe("29.5 KB");
    expect(formatByteSize(14465)).toBe("14.1 KB");
  });

  it("never returns a bare number, so a size is always attributed to a unit", () => {
    for (const bytes of [0, 999, 1024, 1_048_576, 1_073_741_824, 9_999_999_999]) {
      expect(formatByteSize(bytes)).toMatch(/^[\d.]+ (B|KB|MB|GB)$/u);
    }
  });
});
