import { readFileSync, readdirSync } from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

// DFP-006. A single renderer only stays single if the tree says so. This walks
// the source tree — production and tests alike, because a deleted shape's last
// residual has been found in a test file before — and states what may not exist.

const SOURCE_ROOT = path.join(process.cwd(), "src");
const RENDERER = path.join(SOURCE_ROOT, "infra", "platform", "failurePresentation.tsx");

// ApiError declares the shape the renderer reads and its own tests verify that
// declaration. Neither renders anything, and both are named by the specification
// as the failure shape's authority.
const FAILURE_SHAPE_AUTHORITY = new Set([
  RENDERER,
  path.join(SOURCE_ROOT, "infra", "platform", "apiError.ts"),
  path.join(SOURCE_ROOT, "infra", "platform", "apiError.test.ts"),
]);

function sourceFiles(directory: string): readonly string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      return entry.name === "generated" ? [] : sourceFiles(entryPath);
    }
    return /\.tsx?$/u.test(entry.name) ? [entryPath] : [];
  });
}

function read(filePath: string): string {
  return readFileSync(filePath, "utf8");
}

function relative(filePath: string): string {
  return path.relative(SOURCE_ROOT, filePath).split(path.sep).join("/");
}

// This scanner quotes the shapes it forbids, so it must not scan itself.
const SCANNER = path.join(SOURCE_ROOT, "infra", "platform", "failureResidual.test.ts");

const ALL_SOURCES = sourceFiles(SOURCE_ROOT).filter((filePath) => filePath !== SCANNER);

// Every alternative is a whole, correctly spelled word. A character class that
// splits one reads as a misspelling to the repository's spell-check hook, which
// rewrites it in place and silently breaks the pattern.
const FAILURE_HOLDER = "[A-Za-z]*(?:Error|error)|cause|reason|caught|failure";

function matchingSources(pattern: RegExp): readonly string[] {
  return ALL_SOURCES.filter((filePath) => pattern.test(read(filePath))).map(relative);
}

// A module renders when it returns markup or reaches the copy catalog. Both are
// how text arrives in front of a person; a module doing neither cannot put a
// failure there.
const RENDERS = /<[A-Z][A-Za-z]*[\s/>]|\bt\(\s*"/u;

function rendersNothing(filePath: string): boolean {
  return !RENDERS.test(read(filePath));
}

describe("DFP-006 the tree holds one failure renderer and no leftovers", () => {
  it("has no surface that turns a failure into its own copy", () => {
    const ownCopy = new RegExp(
      String.raw`\b(?:${FAILURE_HOLDER})\s*(?:instanceof Error\s*\?[^;]*)?\??\.message\b`,
      "u",
    );
    const offenders = ALL_SOURCES.filter(
      (filePath) => !FAILURE_SHAPE_AUTHORITY.has(filePath) && ownCopy.test(read(filePath)),
    ).map(relative);

    expect(offenders).toEqual([]);
  });

  it("has no surface that stringifies a failure outside the one text authority", () => {
    const stringified = new RegExp(
      String.raw`String\(\s*(?:${FAILURE_HOLDER})\s*\)`,
      "u",
    );
    const offenders = ALL_SOURCES.filter(
      (filePath) =>
        !FAILURE_SHAPE_AUTHORITY.has(filePath) &&
        !rendersNothing(filePath) &&
        stringified.test(read(filePath)),
    ).map(relative);

    expect(offenders).toEqual([]);
  });

  // A module that renders nothing cannot render a failure as its own copy. The
  // only stringification left to it is the diagnostic context a typed error
  // carries for a developer reading a log, which is a different obligation and
  // is required to name what went wrong. The exemption is measured rather than
  // listed, so a module cannot claim it and then start rendering.
  it("exempts only modules that render nothing at all", () => {
    const exempt = ALL_SOURCES.filter(
      (filePath) => !FAILURE_SHAPE_AUTHORITY.has(filePath) && rendersNothing(filePath),
    );

    expect(exempt.filter((filePath) => RENDERS.test(read(filePath))).map(relative)).toEqual(
      [],
    );
  });

  it("declares the failure renderer exactly once", () => {
    expect(matchingSources(/export function FailureNote\b/u)).toEqual([
      "infra/platform/failurePresentation.tsx",
    ]);
    expect(matchingSources(/export function presentApiFailure\b/u)).toEqual([
      "infra/platform/failurePresentation.tsx",
    ]);
  });

  it("keeps every kind-to-sentence decision inside the renderer", () => {
    const kindBranch = /apiProblemCode\s*\(|RemoteProblemKind\.enum\./u;
    const offenders = ALL_SOURCES.filter((filePath) => {
      if (FAILURE_SHAPE_AUTHORITY.has(filePath)) {
        return false;
      }
      const source = read(filePath);
      // Reading a kind to decide control flow (a retry, a refetch) is not copy;
      // reading one to choose a sentence is. Only the latter names the catalog.
      return kindBranch.test(source) && /\bt\(\s*["'`]/u.test(source);
    }).map(relative);

    expect(offenders).toEqual([]);
  });

  it("gives ApiError readers beyond its own module", () => {
    const readers = matchingSources(/from "@\/infra\/platform\/apiError"/u).filter(
      (name) => !name.startsWith("infra/platform/"),
    );

    expect(readers.length).toBeGreaterThan(0);
  });
});
