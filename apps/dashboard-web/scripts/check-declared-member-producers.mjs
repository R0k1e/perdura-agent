import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import {
  analyzeDeclaredMembers,
  createProjectProgram,
  isDeclarableSource,
  isTestSource,
} from "./declared-member-producer-utils.mjs";

// An optional member declared on a type this codebase constructs is filled by
// at least one production construction, or it is not a surface.
//
// See scripts/declared-member-producer-utils.mjs for the predicate's exact
// terms: what counts as a construction, when judgement is withheld, and which
// constructions the check cannot see.

const PROJECT_ROOT = process.cwd();
const SOURCE_ROOT = path.join(PROJECT_ROOT, "src");

function main() {
  if (!fs.existsSync(SOURCE_ROOT)) {
    throw new Error(`check-declared-member-producers: source root is missing under ${PROJECT_ROOT}`);
  }

  const result = analyzeDeclaredMembers({
    isTest: isTestSource,
    judgeSource: isDeclarableSource,
    program: createProjectProgram(PROJECT_ROOT),
    sourceRoot: SOURCE_ROOT,
  });

  const withheld = result.withheld.neverConstructed + result.withheld.opaquelyConstructed;
  if (result.findings.length === 0) {
    process.stdout.write(
      `Declared member producers passed: ${result.judgedCount} of ${result.declaredCount} declared optional ` +
        `member(s) judged, and every one is filled by a production construction ` +
        `(${result.withheld.neverConstructed} withheld on types production never constructs, ` +
        `${result.withheld.opaquelyConstructed} on types production constructs opaquely).\n`,
    );
    return;
  }

  process.stderr.write(
    `Declared member producers failed: ${result.findings.length} of ${result.judgedCount} judged declared ` +
      `optional member(s) are filled by no production construction. A declared member is a promise that some ` +
      `producer may fill it; where nothing does, the declaration and everything downstream of its read — the ` +
      `branch, the attribute, the style, the string — are decided in advance. Remove the member and the code ` +
      `that reads it, or supply the producer it was declared for ` +
      `(${withheld} further member(s) unjudged: see declared-member-producer-utils.mjs):\n`,
  );
  for (const finding of result.findings) {
    const provenance =
      finding.kind === "no-producer"
        ? "no construction anywhere fills it"
        : `only test source fills it: ${finding.producers.map((file) => `src/${file}`).join(", ")}`;
    process.stderr.write(
      `- src/${finding.file}:${finding.line} \`${finding.name}\` on \`${finding.containerLabel}\`: ${provenance}\n`,
    );
  }
  process.exitCode = 1;
}

main();


export const localLaunchContracts = Object.freeze({
  "main": Object.freeze({ effect: "data_only", reason: "Reads the TypeScript declaration/producer graph and reports dead declared members; it performs no environment bootstrap or package acquisition." }),
});
