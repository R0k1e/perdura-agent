import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { randomUUID } from "node:crypto";
import * as ReactDOMClient from "react-dom/client";
import { chromium } from "playwright";
import { afterAll, vi } from "vitest";
import {
  extractCombinatorSelectors,
  extractPercentageMinHeightRules,
  toQueryableSelector,
} from "./style-selector-utils.mjs";

// Produces the render-side half of the combinator reachability proof that
// check-style-reachability.mjs consumes (see that file's `readReachabilityReport`).
//
// The corpus is not hand-built: it is every render this repository's OWN test
// suite already performs, captured as it happens. Two entry points cover the
// whole suite because they are the only two ways a test in this codebase
// produces a live DOM to assert against —
//   - `react-dom/client`'s `createRoot(...).render(...)`, used directly by
//     jsdom `@vitest-environment jsdom` component tests, and
//   - Playwright's `Page#setContent`, used by the `useStyledPage()` harness
//     (src/styles/testUtils.ts) that layout suites render real,
//     shipped-stylesheet pages through.
// Wrapping both (not replacing either) leaves every existing test's behavior
// identical; the wrapper only reads the resulting DOM afterward, which has no
// observable effect on the component or the assertions that follow.
//
// A selector is "reached" the moment ANY one of these captures matches it —
// across the whole suite, not just one file — so coverage grows exactly as
// the suite's own rendering coverage grows, with no separate fixture to keep
// in sync.
//
// Three independent facts are captured per render, not one: whether the FULL
// combinator selector matched, and — separately — whether each of its
// individual compound STEPS (see style-selector-utils.mjs's
// `splitCombinatorChain`) matched anything, in isolation, anywhere. The full
// match answers "is this selector reachable". The per-step match is what
// lets the consumer (check-style-reachability.mjs) tell a genuinely dead
// selector (every step renders somewhere, the relationship never does) apart
// from a selector this suite simply never got around to rendering (at least
// one step never rendered at all) — the corpus can prove the first, and can
// only ever be silent about the second. The third fact is per ELEMENT rather
// than per selector, and is read from the browser's own cascade rather than
// from the stylesheet text: for each element a percentage `min-height` rule
// selects, what `min-height` actually computed to, what its parent's `display`
// computed to, and what its own `position` computed to. Only the Playwright
// path can answer that meaningfully — jsdom component tests render without the
// shipped stylesheets, so every computed value there is the initial one, which
// yields no observation rather than a wrong one.

const projectRoot = process.cwd();
const stylesRoot = path.join(projectRoot, "src", "styles");

function collectStylesheets(directory) {
  const collected = [];
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const entryPath = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      collected.push(...collectStylesheets(entryPath));
      continue;
    }
    if (path.extname(entryPath) === ".css") {
      collected.push(entryPath);
    }
  }
  return collected;
}

// Recomputed independently from the same stylesheet tree
// check-style-reachability.mjs reads, rather than passed in: both processes
// observe the same on-disk files, so both derive the identical selector list
// without needing an IPC channel for it.
const stylesheets = collectStylesheets(stylesRoot);
const combinatorSelectors = extractCombinatorSelectors(stylesheets, projectRoot);

// The third fact captured per render, and the only one that is a COMPUTED
// rather than a structural fact: for each element some rule tries to give a
// percentage `min-height`, what the browser actually computed for it, for its
// parent's `display`, and for its own `position`. Whether that is a defect is
// decided by the consumer (style-selector-utils.mjs's
// `findPercentageMinHeightItemViolations`); this side only reports what it saw.
//
// Scoped to the elements a percentage-`min-height` rule selects rather than to
// every element in the document, because `getComputedStyle` per element per
// render across this whole suite is not free and nothing outside that selector
// set can carry the declaration.
const percentageMinHeightSelectors = [
  ...new Set(
    extractPercentageMinHeightRules(stylesheets, projectRoot).map((rule) =>
      toQueryableSelector(rule.selector),
    ),
  ),
];

const outputPath = process.env.STYLE_SELECTOR_REACHABILITY_OUTPUT;
if (outputPath === undefined || outputPath.length === 0) {
  throw new Error(
    "style-selector-reachability.setup.mjs: STYLE_SELECTOR_REACHABILITY_OUTPUT is not set; " +
      "this setup file must only be loaded by the reachability runner in check-style-reachability.mjs",
  );
}

// Deduplicated once, globally: many selectors share a step (e.g. many rules
// key off `.workbench-ledger-head`), and a step's reachability does not
// depend on which selector it came from — testing it once per unique text
// is both cheaper and the only sound framing (there is exactly one fact,
// "was this compound ever rendered", per unique step text).
const uniqueSteps = [...new Set(combinatorSelectors.flatMap((entry) => entry.steps))];

const matchedIds = new Set();
const matchedSteps = new Set();
const observedMinHeights = new Map();

/**
 * What the browser computed for every element the given selectors reach, as
 * `{ element, minHeight, parent, parentDisplay, position, selectors }`. It
 * decides nothing and filters nothing but reachability of the selector itself.
 * Declared as a closure-free function of its one argument because it is
 * evaluated in two different DOMs: called directly here under jsdom, and
 * serialised into the browser by `page.evaluate` below — so it may name
 * nothing but `document`, `getComputedStyle` and its own parameter.
 */
function collectComputedMinHeights(selectors) {
  const describe = (element) =>
    element.getAttribute("class") === null
      ? `<${element.tagName.toLowerCase()}>`
      : `<${element.tagName.toLowerCase()} class="${element.getAttribute("class")}">`;
  const byElement = new Map();
  for (const selector of selectors) {
    let elements;
    try {
      elements = document.querySelectorAll(selector);
    } catch {
      // Selector syntax this DOM implementation cannot evaluate. Not evidence
      // either way; the other capture path gets its own attempt at it.
      continue;
    }
    for (const element of elements) {
      if (element.parentElement === null) {
        continue;
      }
      if (!byElement.has(element)) {
        byElement.set(element, {
          element: describe(element),
          minHeight: getComputedStyle(element).minHeight,
          parent: describe(element.parentElement),
          parentDisplay: getComputedStyle(element.parentElement).display,
          position: getComputedStyle(element).position,
          selectors: [],
        });
      }
      byElement.get(element).selectors.push(selector);
    }
  }
  return [...byElement.values()];
}

function recordComputedMinHeights(observations) {
  for (const observation of observations) {
    // One entry per distinct computed outcome on a distinct markup shape: the
    // same element rendered by fifty tests is one thing to report, not fifty.
    const key = [
      observation.element,
      observation.parent,
      observation.minHeight,
      observation.parentDisplay,
      observation.position,
    ].join("|");
    if (!observedMinHeights.has(key)) {
      observedMinHeights.set(key, observation);
    }
  }
}

function recordMatches(root) {
  if (root === null || root === undefined || typeof root.querySelectorAll !== "function") {
    return;
  }
  for (const entry of combinatorSelectors) {
    if (matchedIds.has(entry.id)) {
      continue;
    }
    let matches;
    try {
      matches = root.querySelectorAll(entry.queryableSelector);
    } catch {
      // Selector syntax this DOM implementation cannot evaluate (e.g. jsdom's
      // selector engine on a selector real browsers support). Not evidence
      // either way; the Playwright capture path below gets a second chance
      // at the same selector with a full browser engine.
      continue;
    }
    if (matches.length > 0) {
      matchedIds.add(entry.id);
    }
  }
  for (const step of uniqueSteps) {
    if (matchedSteps.has(step)) {
      continue;
    }
    let matches;
    try {
      matches = root.querySelectorAll(step);
    } catch {
      continue;
    }
    if (matches.length > 0) {
      matchedSteps.add(step);
    }
  }
}

// One partial-results file per worker: workers run as separate processes, so
// an in-memory Set here does not survive to be read by
// check-style-reachability.mjs's parent process. Each worker flushes once, at
// teardown, keyed by a random id so concurrent workers never collide.
fs.mkdirSync(outputPath, { recursive: true });
const partialFilePath = path.join(outputPath, `matched-${process.pid}-${randomUUID()}.json`);
afterAll(() => {
  fs.writeFileSync(
    partialFilePath,
    JSON.stringify({
      computedMinHeights: [...observedMinHeights.values()],
      selectors: [...matchedIds],
      steps: [...matchedSteps],
    }),
    "utf8",
  );
});

// jsdom entry point: react-dom/client is wrapped, not replaced, so every
// test's own render() call and returned root behave exactly as before; the
// wrapper only reads document.body afterward.
vi.mock("react-dom/client", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    createRoot(container, options) {
      const root = actual.createRoot(container, options);
      // Reassigned in place (not spread into a new object): React's Root is
      // a class instance whose `unmount` lives on the prototype, so copying
      // only own properties would silently drop it from the returned root.
      const originalRender = root.render.bind(root);
      root.render = (children) => {
        const result = originalRender(children);
        if (typeof document !== "undefined") {
          recordMatches(document.body);
          recordComputedMinHeights(collectComputedMinHeights(percentageMinHeightSelectors));
        }
        return result;
      };
      return root;
    },
  };
});

// Playwright entry point: `Page` is a type-only export of the `playwright`
// package (no runtime class to patch a shared prototype on), so the capture
// is wired at the one place a live page is genuinely reachable — wrapping
// `chromium.launch`, then the `browser` it resolves to, then the `page`
// that resolves to, each as an own-property override on that specific
// instance. This is exactly the call chain useStyledPage() (testUtils.ts)
// already makes (`chromium.launch()` → `browser.newPage()` →
// `page.setContent()`), reached without editing that file.
async function captureLiveDomMatches(page) {
  recordComputedMinHeights(
    await page.evaluate(collectComputedMinHeights, percentageMinHeightSelectors),
  );
  const queryableSelectors = combinatorSelectors
    .filter((entry) => !matchedIds.has(entry.id))
    .map((entry) => ({ id: entry.id, selector: entry.queryableSelector }));
  const pendingSteps = uniqueSteps.filter((step) => !matchedSteps.has(step));
  if (queryableSelectors.length === 0 && pendingSteps.length === 0) {
    return;
  }
  const result = await page.evaluate(
    ({ selectors, steps }) => {
      const matchedSelectorIds = [];
      for (const { id, selector } of selectors) {
        try {
          if (document.querySelectorAll(selector).length > 0) {
            matchedSelectorIds.push(id);
          }
        } catch {
          // Unevaluatable in this engine either; leave unmatched.
        }
      }
      const matchedStepTexts = [];
      for (const step of steps) {
        try {
          if (document.querySelectorAll(step).length > 0) {
            matchedStepTexts.push(step);
          }
        } catch {
          // Unevaluatable in this engine either; leave unmatched.
        }
      }
      return { matchedSelectorIds, matchedStepTexts };
    },
    { selectors: queryableSelectors, steps: pendingSteps },
  );
  for (const id of result.matchedSelectorIds) {
    matchedIds.add(id);
  }
  for (const step of result.matchedStepTexts) {
    matchedSteps.add(step);
  }
}

const originalLaunch = chromium.launch.bind(chromium);
chromium.launch = async (...launchArgs) => {
  const browser = await originalLaunch(...launchArgs);
  const originalNewPage = browser.newPage.bind(browser);
  browser.newPage = async (...newPageArgs) => {
    const page = await originalNewPage(...newPageArgs);
    const originalSetContent = page.setContent.bind(page);
    page.setContent = async (html, options) => {
      const result = await originalSetContent(html, options);
      await captureLiveDomMatches(page);
      return result;
    };
    return page;
  };
  return browser;
};
