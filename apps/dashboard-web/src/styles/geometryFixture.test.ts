import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

// RPC-009. A layout suite is one that asks a browser about geometry, and every
// one of them must resolve against the shipped stylesheet through the single
// helper that inlines it. A suite that reads two or three stylesheets itself is
// asserting about a page that does not exist, and it is exactly the rules it
// did not pick that a cascade defect hides in.

const srcDir = fileURLToPath(new URL("..", import.meta.url));
// The helper is reached by alias from another domain and relatively from within
// this one; both name the same module.
const HELPER_IMPORT = /from "(?:@\/styles\/|\.\/)testUtils"/u;
const HELPER_PATH = join(srcDir, "styles", "testUtils.ts");

function sourceFiles(directory: string): readonly string[] {
  return readdirSync(directory).flatMap((entry) => {
    const path = join(directory, entry);
    if (statSync(path).isDirectory()) {
      return entry === "node_modules" ? [] : sourceFiles(path);
    }
    return path.endsWith(".ts") || path.endsWith(".tsx") ? [path] : [];
  });
}

/**
 * A layout suite is one that asks a browser about geometry. It is recognised by
 * either mark it can carry — reaching for playwright, or reaching for the helper
 * that owns it — so a suite cannot leave the set by going back to doing its own
 * launching, which is the drift this guard exists to catch.
 */
function layoutSuites(): readonly { path: string; source: string }[] {
  return sourceFiles(srcDir)
    .filter((path) => /\.test\.tsx?$/u.test(path) && path !== fileURLToPath(import.meta.url))
    .map((path) => ({ path, source: readFileSync(path, { encoding: "utf-8" }) }))
    .filter(
      ({ source }) =>
        source.includes("from \"playwright\"") || HELPER_IMPORT.test(source),
    );
}

describe("geometry fixture convergence", () => {
  it("resolves every layout suite against the shipped stylesheet barrel", () => {
    const offenders = layoutSuites()
      .filter(({ source }) => !HELPER_IMPORT.test(source))
      .map(({ path }) => path.slice(srcDir.length));

    expect(offenders).toEqual([]);
  });

  // Reading a stylesheet to assert about its declarations is a different act
  // from choosing which stylesheets a rendered page gets. What is forbidden is
  // the second: a suite that fills its own page decides its own cascade.
  it("leaves no layout suite composing the page it measures", () => {
    const offenders = layoutSuites()
      .filter(({ path, source }) =>
        path !== HELPER_PATH
        && (source.includes(".setContent(") || source.includes(".newPage(")),
      )
      .map(({ path }) => path.slice(srcDir.length));

    expect(offenders).toEqual([]);
  });

  it("owns the browser lifecycle in the helper alone", () => {
    const offenders = layoutSuites()
      .filter(({ path, source }) =>
        path !== HELPER_PATH && source.includes("chromium.launch("),
      )
      .map(({ path }) => path.slice(srcDir.length));

    expect(offenders).toEqual([]);
  });
});
