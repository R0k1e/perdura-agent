import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import {
  analyzeDeclaredMembers,
  createProjectProgram,
  isDeclarableSource,
  isTestSource,
} from "./declared-member-producer-utils.mjs";

// An optional boolean member every production construction fills, always with
// the same boolean literal, declares a choice no production caller makes — and
// the branch on the other side of its read never renders.
//
// This is the sibling of check-declared-member-producers.mjs: that one asks
// whether a declared member has a producer at all, this one asks what the
// producers put there. Both verdicts come out of one walk, and they are two
// commands rather than one because their messages are two different sentences.
//
// See scripts/declared-member-producer-utils.mjs for the predicate's exact
// terms, including the two conditions under which it withholds judgement.

const PROJECT_ROOT = process.cwd();
const SOURCE_ROOT = path.join(PROJECT_ROOT, "src");

function main() {
  if (!fs.existsSync(SOURCE_ROOT)) {
    throw new Error(`check-constant-member-fills: source root is missing under ${PROJECT_ROOT}`);
  }

  const result = analyzeDeclaredMembers({
    isTest: isTestSource,
    judgeSource: isDeclarableSource,
    program: createProjectProgram(PROJECT_ROOT),
    sourceRoot: SOURCE_ROOT,
  });

  if (result.constantFindings.length === 0) {
    process.stdout.write(
      `Constant member fills passed: ${result.booleanJudgedCount} judged declared optional boolean ` +
        `member(s), and none of them is filled with one literal by every production construction ` +
        `of its type.\n`,
    );
    return;
  }

  process.stderr.write(
    `Constant member fills failed: ${result.constantFindings.length} of ${result.booleanJudgedCount} ` +
      `judged declared optional boolean member(s) are filled by every production construction of ` +
      `their type, always with the same literal. A declared optional boolean offers a choice; where ` +
      `every producer makes the same one, the branch behind the other value — the wrapper, the ` +
      `attribute, the label, the query it would have run — cannot render. Remove the member and the ` +
      `branch that reads it, or supply the production caller that makes the other choice:\n`,
  );
  for (const finding of result.constantFindings) {
    process.stderr.write(
      `- src/${finding.file}:${finding.line} \`${finding.name}\` on \`${finding.containerLabel}\`: ` +
        `every production construction passes \`${finding.value}\` ` +
        `(${finding.fills.map((file) => `src/${file}`).join(", ")}), and none omits it\n`,
    );
  }
  process.exitCode = 1;
}

main();


export const localLaunchContracts = Object.freeze({
  "main": Object.freeze({ effect: "data_only", reason: "Reads TypeScript declarations and constant member fills using the installed parser; it does not start a compiler or install packages." }),
});
