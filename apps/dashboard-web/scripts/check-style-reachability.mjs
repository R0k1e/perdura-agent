import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import process from "node:process";
import { createRequire } from "node:module";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  DYNAMIC_CLASS_PREFIXES,
  PUBLISHED_CLASS_PREFIXES,
  cssCustomProperties,
  extractCombinatorSelectors,
  extractPercentageMinHeightRules,
  findPercentageMinHeightItemViolations,
  stripComments,
  toQueryableSelector,
} from "./style-selector-utils.mjs";

// Symmetric to check-source-reachability.mjs, but for stylesheets: every class
// defined in the stylesheet tree must be referenced by application source, be a
// declared public surface, or be reachable through a declared dynamic-composition
// prefix. A class that no production module names is dead CSS.
//
// Two further checks live in this file (see `runCombinatorSelectorReachability`
// and `checkPercentageMinHeightItems` below) probing gaps the class-name check
// above cannot see: a class NAME appearing somewhere in source says nothing
// about whether a rule's full selector — combinators included — can ever match,
// and nothing about what the cascade finally computes for a rendered element.
// The second is a hard gate. The first is informational: this render-based
// corpus cannot distinguish "this exact shape is structurally impossible" from
// "this suite simply never rendered this content combination" (a chat bubble
// whose message happens to start with `# heading`, for instance, is a real,
// reachable production render this corpus has no fixture for) — see
// `runCombinatorSelectorReachability`'s own comment for why that distinction
// cannot be proven from renders alone.
//
// Whether a hand-authored fixture reproduces what production renders is a third
// question, and it now has its own authority: `check-fixture-dom-mirror.mjs`.
// The rule that used to sit here read a markup extractor recognising only a
// string literal written directly at a `markup:` field, and 39 of this
// repository's 45 harness fixtures assemble their markup some other way, so it
// reported a clean tree while reading six files.

const PROJECT_ROOT = process.cwd();
const SOURCE_ROOT = path.join(PROJECT_ROOT, "src");
const STYLES_ROOT = path.join(SOURCE_ROOT, "styles");
const INDEX_HTML = path.join(PROJECT_ROOT, "index.html");
const SCRIPTS_ROOT = path.dirname(fileURLToPath(import.meta.url));

const SOURCE_EXTENSIONS = new Set([".ts", ".tsx"]);


const CLASS_SELECTOR_PATTERN = /\.(-?[_a-zA-Z][_a-zA-Z0-9-]*)/g;
const SOURCE_TOKEN_PATTERN = /-?[_a-zA-Z][_a-zA-Z0-9-]*/g;

function isTestSource(filePath) {
  const relativePath = path.relative(SOURCE_ROOT, filePath).split(path.sep).join("/");
  return (
    /(?:^|\/)__tests__\//u.test(relativePath) ||
    /\.(?:spec|test)\.tsx?$/u.test(relativePath) ||
    /(?:^|\/)test(?:Setup|Utils?)\.tsx?$/u.test(relativePath)
  );
}

function collectFiles(directory, predicate) {
  const collected = [];
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      collected.push(...collectFiles(entryPath, predicate));
      continue;
    }
    if (predicate(entryPath)) {
      collected.push(entryPath);
    }
  }
  return collected;
}

// A class name only ever appears in a selector prelude — the text preceding a
// `{`, after the previous block's closing `}`. Splitting on `{` and keeping the
// tail after the last `}` isolates preludes and drops declaration bodies, so
// url()/property values never masquerade as classes, and rules nested inside
// @media/@container/@keyframes are still reached.
function definedClasses(styleText) {
  const classes = new Set();
  const segments = stripComments(styleText).split("{");
  for (let index = 0; index < segments.length - 1; index += 1) {
    const segment = segments[index];
    const prelude = segment.slice(segment.lastIndexOf("}") + 1);
    for (const match of prelude.matchAll(CLASS_SELECTOR_PATTERN)) {
      classes.add(match[1]);
    }
  }
  return classes;
}

function referencedTokens() {
  const tokens = new Set();
  const sources = collectFiles(
    SOURCE_ROOT,
    (filePath) =>
      SOURCE_EXTENSIONS.has(path.extname(filePath)) && !isTestSource(filePath),
  );
  if (fs.existsSync(INDEX_HTML)) {
    sources.push(INDEX_HTML);
  }
  for (const sourcePath of sources) {
    const sourceText = fs.readFileSync(sourcePath, "utf8");
    for (const match of sourceText.matchAll(SOURCE_TOKEN_PATTERN)) {
      tokens.add(match[0]);
    }
  }
  return tokens;
}

// The other half of declaration-versus-reference. `var(--undeclared)` resolves to
// nothing and the whole declaration is dropped in silence, so a mistyped token
// name costs a fill, a colour or a size with no error anywhere. Custom properties
// are also declared from source as inline style objects, which is a declaration
// as much as a `:root` rule is.
const SOURCE_PROPERTY_DECLARATION_PATTERN = /["'`](--[\w-]+)["'`]\s*:/g;

function declaredCustomProperties(stylesheets) {
  const declared = new Set();
  for (const { definitions } of stylesheets.values()) {
    for (const property of definitions) declared.add(property);
  }
  for (const sourcePath of collectFiles(SOURCE_ROOT, (filePath) =>
    SOURCE_EXTENSIONS.has(path.extname(filePath)),
  )) {
    const sourceText = fs.readFileSync(sourcePath, "utf8");
    for (const match of sourceText.matchAll(SOURCE_PROPERTY_DECLARATION_PATTERN)) {
      declared.add(match[1]);
    }
  }
  return declared;
}

function isReachable(className, sourceTokens) {
  if (sourceTokens.has(className)) {
    return true;
  }
  if (PUBLISHED_CLASS_PREFIXES.some((prefix) => className.startsWith(prefix))) {
    return true;
  }
  return DYNAMIC_CLASS_PREFIXES.some((prefix) => className.startsWith(prefix));
}

function relativeStylePath(filePath) {
  return path.relative(PROJECT_ROOT, filePath).split(path.sep).join("/");
}

function dashboardStylesheets() {
  return collectFiles(
    STYLES_ROOT,
    (filePath) => path.extname(filePath) === ".css",
  ).sort((left, right) => left.localeCompare(right));
}

/** True if every combinator in `selector` is one this DOM-interaction corpus
 * cannot simulate — no capture in this checker ever hovers, focuses, checks,
 * or disables anything, it only renders. This is a computed classification
 * over a closed, well-known set of CSS pseudo-classes, not a maintained
 * list: it cannot grow by someone adding an entry, only by a new
 * interaction-only pseudo-class entering the CSS spec.
 */
const INTERACTION_ONLY_PSEUDO_CLASS = /:(?:hover|focus(?:-visible|-within)?|active|checked|disabled|invalid|required|target|placeholder-shown)\b/;

function isInteractionOnlyUnreachable(selector) {
  return INTERACTION_ONLY_PSEUDO_CLASS.test(selector);
}

// There is no declared-exceptions list here. That mechanism only made sense
// while an unmatched-but-structurally-closed selector could fail the build:
// a curated bypass for a small number of individually-reviewed cases. Now
// that `runCombinatorSelectorReachability` never fails the build (see its own
// comment), a list whose only effect would be removing entries from the
// printed informational report is exactly the suppression list this task
// forbids — informational output is printed, not hidden, so there is nothing
// left for such a list to legitimately do.

function checkUndeclaredCustomProperties(stylesheets) {
  const properties = new Map(stylesheets.map((path) => [
    relativeStylePath(path),
    cssCustomProperties(fs.readFileSync(path, "utf8"), path),
  ]));
  const declared = declaredCustomProperties(properties);
  const undeclaredByFile = new Map();
  for (const [file, { references }] of properties) {
    const missing = [...references].filter((property) => !declared.has(property)).sort();
    if (missing.length) undeclaredByFile.set(file, missing);
  }
  if (undeclaredByFile.size === 0) {
    return true;
  }
  const undeclaredTotal = [...undeclaredByFile.values()].reduce(
    (total, names) => total + names.length,
    0,
  );
  process.stderr.write(
    `Style reachability failed: ${undeclaredTotal} undeclared custom property(ies) referenced across ${undeclaredByFile.size} stylesheet(s):\n`,
  );
  for (const [file, names] of [...undeclaredByFile.entries()].sort()) {
    process.stderr.write(`- ${file} (${names.length}):\n`);
    for (const name of names) {
      process.stderr.write(`    var(${name})\n`);
    }
  }
  return false;
}

function checkDeadClasses(stylesheets) {
  const sourceTokens = referencedTokens();
  const deadByFile = new Map();
  let deadTotal = 0;
  let definedTotal = 0;
  for (const stylesheet of stylesheets) {
    const classes = definedClasses(fs.readFileSync(stylesheet, "utf8"));
    definedTotal += classes.size;
    const dead = [...classes]
      .filter((className) => !isReachable(className, sourceTokens))
      .sort((left, right) => left.localeCompare(right));
    if (dead.length > 0) {
      deadByFile.set(relativeStylePath(stylesheet), dead);
      deadTotal += dead.length;
    }
  }

  if (deadTotal === 0) {
    process.stdout.write(
      `Style reachability passed: ${definedTotal} classes across ${stylesheets.length} stylesheets are all referenced.\n`,
    );
    return true;
  }
  process.stderr.write(
    `Style reachability failed: ${deadTotal} unreferenced class(es) across ${deadByFile.size} stylesheet(s):\n`,
  );
  for (const [file, dead] of [...deadByFile.entries()].sort()) {
    process.stderr.write(`- ${file} (${dead.length}):\n`);
    for (const className of dead) {
      process.stderr.write(`    .${className}\n`);
    }
  }
  return false;
}

/**
 * Whether every one of `entry`'s compound steps (see `splitCombinatorChain`)
 * was independently observed matching something, anywhere in the corpus.
 * `entry` itself is already known unmatched as a whole selector when this is
 * called — this separates two shapes of "unmatched" the report treats
 * differently: every part renders somewhere and the relationship between
 * them just never showed up in this corpus (bucketed below as worth a human
 * look), versus at least one part never rendered at all, which makes the
 * selector's non-appearance uninformative either way.
 */
function everyStepIndependentlyRendered(entry, matchedSteps) {
  return entry.steps.every((step) => matchedSteps.has(step));
}

/**
 * Run this repository's own test suite once under
 * style-selector-reachability.setup.mjs and return everything that pass
 * observed: which combinator selectors matched, which of their compound steps
 * matched, and which height authorities were worn together on one element.
 * One render pass, read by both consumers below — the corpus is expensive to
 * produce and identical for either question.
 *
 * The corpus is not hand-built and observation is not guessed: that setup file
 * (loaded into a standalone `vitest run`, see
 * style-selector-reachability.vitest.config.mjs) wraps `react-dom/client`'s
 * `createRoot` and Playwright's `chromium.launch` → `browser.newPage` →
 * `page.setContent` — the only two ways any test in this codebase produces a
 * live DOM — and reads the real result of every render the suite already
 * performs.
 */
function captureRenderCorpus() {
  const outputDir = fs.mkdtempSync(path.join(os.tmpdir(), "style-selector-reachability-"));
  let matched;
  let matchedSteps;
  let computedMinHeights;
  try {
    const vitestConfig = path.join(SCRIPTS_ROOT, "style-selector-reachability.vitest.config.mjs");
    // Resolved via require, not a guessed `node_modules/vitest` path: this
    // workspace hoists vitest to the repo root, one level above
    // PROJECT_ROOT, so a hardcoded relative path would miss it there.
    const require = createRequire(import.meta.url);
    const vitestPackageJsonPath = require.resolve("vitest/package.json");
    const vitestBinPath = path.join(
      path.dirname(vitestPackageJsonPath),
      require("vitest/package.json").bin.vitest,
    );
    const result = spawnSync(
      process.execPath,
      [vitestBinPath, "run", "--config", vitestConfig],
      {
        cwd: PROJECT_ROOT,
        encoding: "utf8",
        env: { ...process.env, STYLE_SELECTOR_REACHABILITY_OUTPUT: outputDir },
        maxBuffer: 1024 * 1024 * 64,
      },
    );
    if (result.error !== undefined || result.status === null) {
      throw new Error(
        `check-style-reachability: the reachability render pass could not run at all: ` +
          `${result.error?.message ?? `killed by signal ${result.signal}`}\n` +
          `${result.stdout ?? ""}\n${result.stderr ?? ""}`,
      );
    }
    // A non-zero exit here means a TEST assertion failed, not that rendering
    // didn't happen — this checker only reads what got rendered, so it
    // proceeds regardless (an infrastructure failure, caught above, is the
    // one thing that actually invalidates the capture).
    matched = new Set();
    matchedSteps = new Set();
    const observationsByKey = new Map();
    for (const entry of fs.readdirSync(outputDir)) {
      const partial = JSON.parse(fs.readFileSync(path.join(outputDir, entry), "utf8"));
      for (const id of partial.selectors) {
        matched.add(id);
      }
      for (const step of partial.steps) {
        matchedSteps.add(step);
      }
      for (const observation of partial.computedMinHeights) {
        // Workers observe independently and overlap freely; the same element
        // computing the same way in three workers is still one finding.
        observationsByKey.set(
          [
            observation.element,
            observation.parent,
            observation.minHeight,
            observation.parentDisplay,
            observation.position,
          ].join("|"),
          observation,
        );
      }
    }
    computedMinHeights = [...observationsByKey.values()];
    if (matched.size === 0 && matchedSteps.size === 0 && result.status !== 0) {
      throw new Error(
        `check-style-reachability: the reachability render pass produced no captures and exited ` +
          `${result.status} — the render suite itself is broken, not merely selector-unreachable:\n` +
          `${result.stdout ?? ""}\n${result.stderr ?? ""}`,
      );
    }
  } finally {
    fs.rmSync(outputDir, { recursive: true, force: true });
  }
  return { computedMinHeights, matched, matchedSteps };
}

/**
 * Informational only — this check never fails the build (see `main`). Every
 * combinator-bearing selector (descendant, `>`, `+`, `~`) is checked against
 * every render this repository's own test suite produces — class-name
 * presence alone (the check above) cannot see a selector whose combinator
 * chain no captured render ever satisfies — and each unmatched selector is
 * sorted into one of two buckets purely as a triage aid for a human:
 *
 *   - every compound step rendered somewhere in the corpus, but never in the
 *     relationship this selector declares between them; or
 *   - at least one step never rendered at all, so the selector's own
 *     non-appearance says nothing about it.
 *
 * "Rendered" means rendered, not guessed: see `captureRenderCorpus` above and
 * style-selector-reachability.setup.mjs for how the corpus is produced.
 *
 * Neither bucket is proof of anything. "Every part renders, but never
 * together" tells structurally-impossible markup apart from
 * combinatorially-uncovered markup only for closed structural compositions;
 * for content-driven UI it cannot. `.chat-bubble .markdown-block h1` is a
 * real, reachable production render — an agent's message starting with
 * `# heading` produces it — that this render corpus simply has no fixture
 * for; the first bucket cannot distinguish that case from a rule whose
 * target markup genuinely no longer exists. So this function only ever
 * prints both buckets and returns; the judgment of which selectors in the
 * first bucket are actually dead is a manual review, done once by reading
 * the components each selector names (see this repository's own such review
 * for the selectors it already cleared or removed). A selector this
 * DOM-interaction corpus cannot exercise at all (`:hover` with nothing
 * simulating a hover) is excluded from both buckets before this split — see
 * `isInteractionOnlyUnreachable` — because for those the corpus can never
 * answer either question, not even provisionally.
 */
function runCombinatorSelectorReachability(allSelectors, { matched, matchedSteps }) {
  if (allSelectors.length === 0) {
    process.stdout.write("Combinator selector reachability: no combinator selectors declared.\n");
    return;
  }
  const unmatched = allSelectors.filter((entry) => !matched.has(entry.id));
  const exempt = unmatched.filter((entry) => isInteractionOnlyUnreachable(entry.selector));
  const candidates = unmatched.filter((entry) => !exempt.includes(entry));
  const worthAHumanLook = candidates.filter((entry) => everyStepIndependentlyRendered(entry, matchedSteps));
  const unobserved = candidates.filter((entry) => !everyStepIndependentlyRendered(entry, matchedSteps));

  if (worthAHumanLook.length === 0) {
    process.stdout.write(
      `Combinator selector reachability (informational, does not affect the build): ` +
        `${matched.size}/${allSelectors.length} combinator selector(s) observed reachable ` +
        `(${exempt.length} excluded as interaction-only; ${unobserved.length} unobserved — at least ` +
        `one compound step never rendered at all, so their absence proves nothing).\n`,
    );
    return;
  }

  const byFile = new Map();
  for (const entry of worthAHumanLook) {
    if (!byFile.has(entry.file)) {
      byFile.set(entry.file, []);
    }
    byFile.get(entry.file).push(entry);
  }
  process.stdout.write(
    `Combinator selector reachability (informational, does not affect the build): ` +
      `${worthAHumanLook.length} selector(s) across ${byFile.size} stylesheet(s) had every compound ` +
      `step render somewhere in this suite, but this selector's own relationship between those steps ` +
      `was never observed — the parts render, this combination was never observed in the suite; worth ` +
      `a human look, not proof the rule is dead (${unobserved.length} additional selector(s) are ` +
      `merely unobserved — at least one step never rendered at all, so their absence proves nothing; ` +
      `${exempt.length} excluded as interaction-only):\n`,
  );
  for (const [file, entries] of [...byFile.entries()].sort()) {
    process.stdout.write(`- ${file} (${entries.length}):\n`);
    for (const entry of entries.sort((left, right) => left.line - right.line)) {
      process.stdout.write(
        `    line ${entry.line}: "${entry.selector}" — steps [${entry.steps.map((step) => `"${step}"`).join(", ")}] ` +
          `each render independently, but this combination was never observed in the suite; worth a human look\n`,
      );
    }
  }
}

/**
 * Hole 3: a percentage `min-height` on a flex or grid item.
 *
 * The invariant: **a flex or grid item may not carry a percentage
 * `min-height`.** An item that must fill its parent says so with
 * `flex: 1 1 auto` + `min-height: 0`, or a `minmax(0, 1fr)` track — never with
 * a percentage floor, which resolves against the parent's whole height as
 * though the item were its only child, and then blocks the shrink that would
 * resolve the overflow.
 *
 * This is exactly what this repository shipped and clipped a composer with:
 * `.agent-channel` carried `min-height: 100%` inside the centre flow, whose
 * scope head already occupied part of that parent, so the conversation
 * overflowed by exactly the head's height and `overflow: hidden` took the
 * composer with it. A percentage floor cannot be made safe by adjusting the
 * other declarations around it; it is wrong on an item, and only on an item.
 *
 * Both halves are read from the browser rather than from stylesheet text, and
 * that is what makes the check precise. The percentage must be what the
 * cascade actually COMPUTED for the element — an unsatisfied `@container` or a
 * later `min-height: 0` computes to something else and is not reported, so the
 * responsive `.settings-layout` rule, which only applies below 480px, never
 * appears — and the parent must be what the cascade actually computed as a
 * flex or grid container, which no static parse of a class list can know.
 *
 * It reports only elements it OBSERVED rendering, which is why it can be a
 * hard gate where `runCombinatorSelectorReachability` cannot: the limit that
 * check documents runs the other way here. Every finding is a real element the
 * suite really rendered; an unrendered element is silently missed, never
 * wrongly reported.
 */
function checkPercentageMinHeightItems(rules, observations) {
  const violations = findPercentageMinHeightItemViolations(observations);

  if (violations.length === 0) {
    process.stdout.write(
      `Percentage min-height passed: ${rules.length} rule(s) author a percentage min-height, and no ` +
        `element rendered by this suite computes one while being a flex or grid item.\n`,
    );
    return true;
  }

  process.stderr.write(
    `Style reachability failed: ${violations.length} rendered element(s) are a flex or grid item ` +
      `carrying a percentage min-height. A percentage min-height resolves against the parent's whole ` +
      `height as though the item were its only child, then refuses to shrink below it, so the item ` +
      `overflows by exactly its siblings' height and whatever sits at its end is clipped. An item ` +
      `that must fill its parent says so with \`flex: 1 1 auto\` + \`min-height: 0\`, or a ` +
      `\`minmax(0, 1fr)\` track:\n`,
  );
  for (const violation of violations) {
    process.stderr.write(
      `- ${violation.element}\n` +
        `      computes min-height: ${violation.minHeight}, inside ${violation.parent}\n` +
        `      whose computed display is ${violation.parentDisplay}, making this element an item of it\n`,
    );
    const authoring = rules.filter((rule) =>
      violation.selectors.includes(toQueryableSelector(rule.selector)),
    );
    for (const rule of authoring) {
      process.stderr.write(`      declared at ${rule.describe()}\n`);
    }
  }
  return false;
}

const STALE_BUNDLE =
  "check-style-reachability: the Dashboard release input is not fresh. " +
  "A copied or stale bundle is not acceptance. " +
  "Run mise exec -- just prepare.";

function packageVersion(name) {
  try {
    const require = createRequire(import.meta.url);
    const version = require(`${name}/package.json`).version;
    return typeof version === "string" && version ? version : null;
  } catch {
    return null;
  }
}

export function corpusKey(fingerprint) {
  if (typeof fingerprint !== "string" || fingerprint.length === 0) {
    return null;
  }
  const vitest = packageVersion("vitest");
  const playwright = packageVersion("playwright");
  if (vitest === null || playwright === null) {
    return null;
  }
  for (const [name, value] of Object.entries(process.env)) {
    if (name.startsWith("VITE_") && name !== "VITE_PERDURA_DASHBOARD_OUTPUT_DIR" && value !== undefined) {
      return null;
    }
  }
  return createHash("sha256")
    .update(fingerprint)
    .update("\0")
    .update(process.version)
    .update("\0")
    .update(vitest)
    .update("\0")
    .update(playwright)
    .digest("hex");
}

export function readReleaseState() {
  // The script lives in apps/dashboard-web/scripts. The checkout is three
  // directories above that file, not the Dashboard package directory.
  const checkout = path.resolve(SCRIPTS_ROOT, "../../..");
  const result = spawnSync(
    "uv",
    [
      "run",
      "--no-sync",
      "python",
      "tools/perdura_development/scripts/validation/dashboard_release_input.py",
      "--release-state",
      checkout,
    ],
    { cwd: checkout, encoding: "utf8" },
  );
  if (result.error !== undefined || result.status !== 0) {
    throw new Error(STALE_BUNDLE);
  }
  let parsed;
  try {
    parsed = JSON.parse(result.stdout);
  } catch {
    throw new Error(STALE_BUNDLE);
  }
  if (
    parsed === null ||
    typeof parsed !== "object" ||
    (parsed.state !== "fresh" && parsed.state !== "stale" && parsed.state !== "absent") ||
    typeof parsed.fingerprint !== "string" ||
    typeof parsed.cache_dir !== "string"
  ) {
    throw new Error(STALE_BUNDLE);
  }
  return parsed;
}

export function storedCorpus(cacheDir, key) {
  if (key === null) {
    return null;
  }
  const cachePath = path.join(cacheDir, "dead-style", `${key}.json`);
  if (!fs.existsSync(cachePath)) {
    return null;
  }
  try {
    const parsed = JSON.parse(fs.readFileSync(cachePath, "utf8"));
    if (
      parsed === null ||
      parsed.key !== key ||
      !Array.isArray(parsed.matched) ||
      !Array.isArray(parsed.matchedSteps) ||
      !Array.isArray(parsed.computedMinHeights)
    ) {
      return null;
    }
    return {
      computedMinHeights: parsed.computedMinHeights,
      matched: new Set(parsed.matched),
      matchedSteps: new Set(parsed.matchedSteps),
    };
  } catch {
    return null;
  }
}

function publishCorpus(cacheDir, key, corpus) {
  const directory = path.join(cacheDir, "dead-style");
  fs.mkdirSync(directory, { recursive: true });
  const temporary = path.join(directory, `.${key}.${process.pid}.tmp`);
  fs.writeFileSync(
    temporary,
    JSON.stringify({
      key,
      matched: [...corpus.matched],
      matchedSteps: [...corpus.matchedSteps],
      computedMinHeights: corpus.computedMinHeights,
    }),
  );
  fs.renameSync(temporary, path.join(directory, `${key}.json`));
}

export function loadCorpus(release) {
  const key = corpusKey(release.fingerprint);
  const stored = key === null ? null : storedCorpus(release.cache_dir, key);
  if (stored !== null) {
    process.stderr.write("dead-style corpus=hit\n");
    return stored;
  }
  process.stderr.write("dead-style corpus=miss\n");
  const corpus = captureRenderCorpus();
  if (key !== null) {
    publishCorpus(release.cache_dir, key, corpus);
  }
  return corpus;
}

async function main() {
  if (!fs.existsSync(STYLES_ROOT)) {
    throw new Error(`check-style-reachability: styles root is missing: ${STYLES_ROOT}`);
  }
  const stylesheets = dashboardStylesheets();

  const propertiesOk = checkUndeclaredCustomProperties(stylesheets);
  const classesOk = propertiesOk ? checkDeadClasses(stylesheets) : false;
  const combinatorSelectors = extractCombinatorSelectors(stylesheets, PROJECT_ROOT);
  const release = readReleaseState();
  if (release.state !== "fresh" || release.fingerprint.length === 0) {
    throw new Error(STALE_BUNDLE);
  }
  const corpus = loadCorpus(release);
  // Informational only — see runCombinatorSelectorReachability's own comment
  // for why render-based non-appearance cannot be treated as proof for
  // content-driven UI. It prints its report and never contributes to
  // process.exitCode.
  runCombinatorSelectorReachability(combinatorSelectors, corpus);
  const minHeightOk = checkPercentageMinHeightItems(
    extractPercentageMinHeightRules(stylesheets, PROJECT_ROOT),
    corpus.computedMinHeights,
  );

  if (!propertiesOk || !classesOk || !minHeightOk) {
    process.exitCode = 1;
  }
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  await main();
}


export const localLaunchContracts = Object.freeze({
  "main": Object.freeze({ effect: "data_only", reason: "Reads source and styles, asks the existing Dashboard release-input authority whether the bundle is fresh, and compares selector reachability against the observed render corpus. It does not install dependencies or build the bundle." }),
  "readReleaseState": Object.freeze({ effect: "data_only", reason: "Asks the existing Dashboard release-input authority for freshness and does not install tools or build the bundle." }),
  "captureRenderCorpus": Object.freeze({ effect: "prepared_runtime", reason: "Runs the already installed Vitest CLI through process.execPath with the checked-in style capture configuration and a scratch output directory; it never runs npm install or acquires Chromium." }),
});
