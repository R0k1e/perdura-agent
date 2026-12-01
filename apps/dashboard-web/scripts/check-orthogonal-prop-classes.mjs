import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import {
  buildStyleIndex,
  findConflicts,
  parseRules,
  readComponentClassPairs,
} from "./orthogonal-prop-class-utils.mjs";

// Two class names a single component composes from ORTHOGONAL PUBLIC PROPS must
// not declare the same CSS property.
//
// The component's own prop types enumerate the class pairs; each pair is then
// asked of the stylesheet whether one property has two owners. No CSS reasoning
// is involved and no render is sampled: the input is the declared props, which
// is why this is its own check rather than a clause inside the reachability
// scripts. Those walk a fixture corpus of rendered DOM and can only speak about
// combinations something happened to render; a prop cross-product is total over
// what a caller is allowed to write, including the combinations no fixture and
// no call site has reached yet.
//
// The defect it names is the one it was written for. `Button` presented
// `variant` and `size` as independent props, so `<Button variant="secondary"
// size="sm">` emitted `btn btn--secondary btn--sm`. `.btn--sm` declared
// `min-height: 0`; `.btn--secondary` declared `min-height: 32px`; equal
// specificity, and `.btn--secondary` came later in primitives.css. The size axis
// was therefore settled by line number, `size="sm"` computed to nothing for the
// bordered pill, and eleven call sites rendered a button one size larger than
// they asked for.
//
// See scripts/orthogonal-prop-class-utils.mjs for the predicate's exact terms —
// what counts as a base, what counts as an already-resolved pair, and where the
// evaluation stops.

const PROJECT_ROOT = process.cwd();
const SOURCE_ROOT = path.join(PROJECT_ROOT, "src");
const STYLES_ROOT = path.join(SOURCE_ROOT, "styles");

function stylesheetPaths(directory) {
  const collected = [];
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      collected.push(...stylesheetPaths(entryPath));
      continue;
    }
    if (entryPath.endsWith(".css")) {
      collected.push(entryPath);
    }
  }
  return collected.sort();
}

function describe(sites) {
  return sites.map((site) => `${site.file}:${site.line}`).join(", ");
}

function main() {
  if (!fs.existsSync(SOURCE_ROOT) || !fs.existsSync(STYLES_ROOT)) {
    throw new Error(`check-orthogonal-prop-classes: source or styles root is missing under ${PROJECT_ROOT}`);
  }

  const pairs = readComponentClassPairs(SOURCE_ROOT);
  const rules = stylesheetPaths(STYLES_ROOT).flatMap((filePath) =>
    parseRules(
      fs.readFileSync(filePath, "utf8"),
      path.relative(PROJECT_ROOT, filePath).split(path.sep).join("/"),
    ),
  );
  const conflicts = findConflicts(pairs, buildStyleIndex(rules));
  const components = new Set(pairs.map((pair) => `${pair.file}#${pair.component}`));

  if (conflicts.length === 0) {
    process.stdout.write(
      `Orthogonal prop classes passed: ${pairs.length} class pair(s) composed from separate public props ` +
        `across ${components.size} component(s), checked against ${rules.length} rule(s); no pair declares ` +
        `the same property twice.\n`,
    );
    return;
  }

  process.stderr.write(
    `Orthogonal prop classes failed: ${conflicts.length} property/pair conflict(s). A component that takes ` +
      `two props has promised they are two axes; two same-specificity class rules declaring one property ` +
      `break that promise, and which prop the reader actually gets is decided by stylesheet order. Give the ` +
      `property one owner, or name the pair in a compound selector that declares it:\n`,
  );
  for (const conflict of conflicts) {
    process.stderr.write(
      `- src/${conflict.file} ${conflict.component}: props \`${conflict.leftProp}\` and ` +
        `\`${conflict.rightProp}\` compose .${conflict.leftClass} and .${conflict.rightClass} onto one ` +
        `element, and both declare ${conflict.property}\n` +
        `      .${conflict.leftClass} declares ${conflict.property} at ${describe(conflict.leftSites)}\n` +
        `      .${conflict.rightClass} declares ${conflict.property} at ${describe(conflict.rightSites)}\n`,
    );
  }
  process.exitCode = 1;
}

main();


export const localLaunchContracts = Object.freeze({
  "main": Object.freeze({ effect: "data_only", reason: "Parses the checked-in TypeScript prop-class declarations and reports axis overlap; this analysis reads source without invoking a package manager." }),
});
