import path from "node:path";
import process from "node:process";
import ts from "typescript";
import { describe, expect, it } from "vitest";
import { RemoteProblemKind } from "@/generated/ui/schemas";
import { en } from "@/infra/i18n/catalog";
import { zhCN } from "@/infra/i18n/locales/zh-CN";

// DFP-005. The claim under test is not "a lookup succeeds" — it is that the
// Dashboard cannot be built while the wire contract carries a kind the copy
// catalog has not named. Demonstrating that requires compiling a source that
// grows the enum and observing the compiler refuse it, so this test runs the
// real TypeScript compiler over the real project configuration.

const PROJECT_ROOT = process.cwd();
const UNNAMED_KIND = "quota_exhausted";

function typeCheck(source: string): readonly string[] {
  const virtualPath = path.join(PROJECT_ROOT, "src", "infra", "platform", "totalityProbe.ts");
  const configFile = ts.readConfigFile(
    path.join(PROJECT_ROOT, "tsconfig.json"),
    ts.sys.readFile,
  );
  const parsed = ts.parseJsonConfigFileContent(configFile.config, ts.sys, PROJECT_ROOT);
  const host = ts.createCompilerHost(parsed.options, true);
  const readFromDisk = host.getSourceFile.bind(host);
  host.getSourceFile = (fileName, languageVersion, onError, shouldCreate) =>
    path.normalize(fileName) === virtualPath
      ? ts.createSourceFile(fileName, source, languageVersion, true)
      : readFromDisk(fileName, languageVersion, onError, shouldCreate);
  const existsOnDisk = host.fileExists.bind(host);
  host.fileExists = (fileName) =>
    path.normalize(fileName) === virtualPath || existsOnDisk(fileName);
  const contentsOnDisk = host.readFile.bind(host);
  host.readFile = (fileName) =>
    path.normalize(fileName) === virtualPath ? source : contentsOnDisk(fileName);

  const program = ts.createProgram([virtualPath], parsed.options, host);
  return ts
    .getPreEmitDiagnostics(program, program.getSourceFile(virtualPath))
    .map((diagnostic) => ts.flattenDiagnosticMessageText(diagnostic.messageText, " "));
}

// Each case builds a real TypeScript program over the whole source tree, which
// is what makes this a compile-time guarantee rather than a lookup assertion.
// The cost is seconds, and it grows with the tree.
const TYPE_CHECK_TIMEOUT_MS = 60_000;

describe("DFP-005 the kind copy map is total over the wire contract", () => {
  it("refuses to compile a copy catalog that has not named a new wire kind", () => {
    const diagnostics = typeCheck(`
      import type { RemoteProblemKindOutput } from "@/generated/ui/schemas";
      import { failure } from "@/infra/i18n/domains/failure";

      type GrownWireContract = RemoteProblemKindOutput | "${UNNAMED_KIND}";

      export const copy: Record<GrownWireContract, string> = failure.kind;
    `);

    expect(diagnostics.join("\n")).toContain(UNNAMED_KIND);
  }, TYPE_CHECK_TIMEOUT_MS);

  it("refuses to compile a translation key derived from an unnamed wire kind", () => {
    const diagnostics = typeCheck(`
      import type { RemoteProblemKindOutput } from "@/generated/ui/schemas";
      import type { TranslationKey } from "@/infra/i18n/t";

      type GrownWireContract = RemoteProblemKindOutput | "${UNNAMED_KIND}";

      export const key = (code: GrownWireContract): TranslationKey =>
        \`failure.kind.\${code}\`;
    `);

    expect(diagnostics.join("\n")).toContain(`failure.kind.${UNNAMED_KIND}`);
  }, TYPE_CHECK_TIMEOUT_MS);

  it("compiles the same shapes against the wire contract as it stands", () => {
    const diagnostics = typeCheck(`
      import type { RemoteProblemKindOutput } from "@/generated/ui/schemas";
      import type { TranslationKey } from "@/infra/i18n/t";
      import { failure } from "@/infra/i18n/domains/failure";

      export const copy: Record<RemoteProblemKindOutput, string> = failure.kind;
      export const key = (code: RemoteProblemKindOutput): TranslationKey =>
        \`failure.kind.\${code}\`;
    `);

    expect(diagnostics).toEqual([]);
  }, TYPE_CHECK_TIMEOUT_MS);

  it("carries a distinct sentence for every wire kind in both catalogs", () => {
    const wireKinds = [...RemoteProblemKind.options].sort();

    expect(Object.keys(en.failure.kind).sort()).toEqual(wireKinds);
    expect(Object.keys(zhCN.failure.kind).sort()).toEqual(wireKinds);
    expect(new Set(Object.values(en.failure.kind)).size).toBe(wireKinds.length);
    expect(new Set(Object.values(zhCN.failure.kind)).size).toBe(wireKinds.length);
  });
});
