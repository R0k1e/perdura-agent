import { describe, expect, it } from "vitest";
import { resolveRelativeFilePath } from "./fileLinks";

describe("resolveRelativeFilePath", () => {
  it("resolves a rooted target against the store and a relative target against the file's directory", () => {
    expect(
      resolveRelativeFilePath("shared/memory/projects", "/glossary.md", "shared/memory"),
    ).toBe("shared/memory/glossary.md");
    expect(
      resolveRelativeFilePath(
        "shared/memory/projects",
        "perdura/okf-gaps.md",
        "shared/memory",
      ),
    ).toBe("shared/memory/projects/perdura/okf-gaps.md");
  });

  it("opens a directory row as that directory's index", () => {
    expect(resolveRelativeFilePath("shared/memory", "projects/", "shared/memory")).toBe(
      "shared/memory/projects/index.md",
    );
    expect(resolveRelativeFilePath("", "/projects/", "")).toBe("projects/index.md");
  });
});
