import fs from "node:fs";
import path from "node:path";
import postcss from "postcss";

// Shared selector-level parsing for the style reachability gate.
//
// check-style-reachability.mjs's original check only asked "does this class
// NAME appear somewhere in source" — sufficient for a bare class selector, but
// blind to a rule's full selector shape. A selector such as
// `.a > .b > strong` can have every one of `.a`, `.b`, `strong` individually
// present in source while the exact parent-child chain it declares never
// occurs anywhere the app renders — the selector matches nothing, silently.
// This module extracts, for every rule in a stylesheet, which of its
// comma-separated selectors carry a combinator (descendant, `>`, `+`, `~`)
// and therefore require a reachability PROOF beyond name presence — see
// style-selector-reachability.setup.mjs for how that proof is produced.

// The class-name vocabulary a stylesheet class or a hand-typed fixture class
// is judged reachable against. It is declared once here because two checks ask
// the same question of it: check-style-reachability.mjs asks whether a rule
// in the shipped stylesheet can ever apply, and check-fixture-dom-mirror.mjs
// asks whether a class a fixture typed names anything the product renders.

// Published app capsule classes are consumed outside the Dashboard source tree.
export const PUBLISHED_CLASS_PREFIXES = ["pl-"];

// Classes assembled at runtime as `PREFIX${expr}`; the composed name never
// appears literally in source, so the stems are declared here. Declared, never
// inferred: the list is derived from actual composition sites, not from a
// pattern guessed to silence the checker.
//
// The `is-` state prefix is composed as `... is-${expr}` across the production
// tree, where `expr` is a tone/status/state enum and, at one site, an unbounded
// server string (`step-status-state is-${stepDotTone(step.status)}` narrows, while
// `work-item-context-phase is-${item.phase}` does not — phase is typed `string`).
// Because a composed `is-*` name never appears literally and the open case cannot
// be enumerated, `is-` is declared live wholesale. This matches the specification,
// which records that compound-selector deaths such as the `.is-title` variant are
// invisible to class-name extraction and are cleared by a manual per-file pass
// rather than by this checker.
//
// The composing modules are found by `rg -l 'is-\${' src` rather than listed here:
// the list this comment used to carry named two sites that no longer exist, which
// is what a hand-kept enumeration of a searchable fact becomes.
export const DYNAMIC_CLASS_PREFIXES = [
  "tree-node--", // DisclosureTreeNode composes branch/leaf kind.
  "is-", // `... is-${enum|string}` state composition (see above)
  "loading-indicator--", // src/primitives/LoadingIndicator.tsx: `loading-indicator--${layout|size}`
  "chat-bubble-row--", // src/domains/chat/ChatBubble.tsx: `chat-bubble-row--${kind}`
  "hljs-", // src/primitives/CodeBlock.tsx: highlight.js token classes composed at runtime by lowlight
  "modal-surface--", // src/primitives/dialog/AppDialog.tsx: `modal-surface--${heightTier}`
];


/** One selector requiring combinator-level proof, located precisely enough to act on. */
export class CombinatorSelector {
  constructor({ combinators, file, line, queryableSelector, selector, steps }) {
    this.combinators = combinators;
    this.file = file;
    this.line = line;
    this.queryableSelector = queryableSelector;
    this.selector = selector;
    this.id = `${file}::${selector}`;
    // The compound selectors the combinator chain relates, in order, each
    // independently queryable — the evidence a render-based reachability
    // proof needs to tell "every part renders, but never in this
    // relationship" (a real dead selector) apart from "at least one part was
    // never rendered at all" (an unproven gap, not a defect). See
    // check-style-reachability.mjs's `classifyUnmatchedCombinatorSelector`.
    this.steps = steps;
  }
}

/**
 * Blank out `/* … *\/` comments while preserving every character offset and
 * every newline, so an offset computed on the returned text addresses the same
 * character of the original and `lineAt` over the original reports the true
 * source line. Collapsing a comment to a single space instead — which this
 * repository's stylesheets, whose rules are introduced by multi-line comments,
 * would feel on nearly every rule — shifts every subsequent offset backwards by
 * the comment's length and reports rules many lines earlier than they are.
 */
export function stripComments(styleText) {
  return styleText.replace(/\/\*[\s\S]*?\*\//g, (comment) =>
    comment.replace(/[^\n]/g, " "),
  );
}

export function cssCustomProperties(css, name) {
  const definitions = new Set();
  const references = new Set();
  const collectReferences = (value) => {
    for (const [, property] of value.matchAll(/\bvar\(\s*(--[\w-]+)/gi)) {
      references.add(property);
    }
  };
  const theme = postcss.parse(css, { from: name });
  theme.walkDecls(({ prop, value }) => {
    if (prop.startsWith("--")) definitions.add(prop);
    collectReferences(value);
  });
  theme.walkAtRules(({ name, params }) => {
    if (name === "property") definitions.add(params.trim());
    collectReferences(params);
  });
  return { definitions, references };
}

/**
 * Replace the contents of quoted strings, `[...]` attribute selectors, and
 * `(...)` functional-pseudo arguments with a neutral filler character of the
 * same length, so a depth-0 regex scan cannot mistake `nth-child(2n + 1)`'s
 * `+`, or `[class~="a b"]`'s `~`/space, for a real combinator. Length is
 * preserved so callers needing offsets into the original text stay aligned.
 */
function maskProtectedRegions(text) {
  let result = "";
  let depth = 0;
  let quote = null;
  for (const ch of text) {
    if (quote !== null) {
      result += ch === quote ? ((quote = null), "Q") : "Q";
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      result += "Q";
      continue;
    }
    if (ch === "(" || ch === "[") {
      depth += 1;
      result += "P";
      continue;
    }
    if (ch === ")" || ch === "]") {
      depth -= 1;
      result += "P";
      continue;
    }
    result += depth > 0 ? "P" : ch;
  }
  return result;
}

/**
 * Split a selector list on its top-level commas — the ones that separate
 * whole selectors, not the ones inside `:is(a, b)` or `[data-x="a,b"]`.
 */
export function splitSelectorList(selectorListText) {
  const masked = maskProtectedRegions(selectorListText);
  const parts = [];
  let start = 0;
  for (let index = 0; index < masked.length; index += 1) {
    if (masked[index] === ",") {
      parts.push(selectorListText.slice(start, index));
      start = index + 1;
    }
  }
  parts.push(selectorListText.slice(start));
  return parts.map((part) => part.trim()).filter((part) => part.length > 0);
}

/**
 * Which top-level combinators (`>`, `+`, `~`, and `" "` for descendant)
 * a single selector (no top-level commas) declares. Whitespace only counts
 * as a descendant combinator when it separates two real compound selectors —
 * not leading/trailing whitespace and not the padding already consumed by an
 * explicit combinator.
 */
export function topLevelCombinators(selector) {
  const masked = maskProtectedRegions(selector).trim();
  const normalized = masked.replace(/\s*([>+~])\s*/g, "$1");
  const found = new Set();
  for (const ch of normalized) {
    if (ch === ">" || ch === "+" || ch === "~") {
      found.add(ch);
    }
  }
  if (/\s/.test(normalized)) {
    found.add(" ");
  }
  return [...found];
}

/**
 * The ordered compound selectors a combinator chain relates — `.a > .b
 * strong` splits into `[".a", ".b", "strong"]`. Each step is independently
 * queryable: it is exactly what a plain `querySelectorAll` call would need
 * to test whether that one compound, alone, ever appears in a render,
 * without regard to the relationship the full selector demands. Built with
 * the same depth/quote tracking as `maskProtectedRegions`, but walked once
 * directly over the real selector text so step substrings never need to be
 * re-derived from a masked copy.
 */
export function splitCombinatorChain(selector) {
  const steps = [];
  let current = "";
  let depth = 0;
  let quote = null;
  let index = 0;
  const length = selector.length;

  function flushIfNonEmpty() {
    const trimmed = current.trim();
    if (trimmed.length > 0) {
      steps.push(trimmed);
    }
    current = "";
  }

  while (index < length) {
    const ch = selector[index];
    if (quote !== null) {
      current += ch;
      if (ch === quote) {
        quote = null;
      }
      index += 1;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      current += ch;
      index += 1;
      continue;
    }
    if (ch === "(" || ch === "[") {
      depth += 1;
      current += ch;
      index += 1;
      continue;
    }
    if (ch === ")" || ch === "]") {
      depth -= 1;
      current += ch;
      index += 1;
      continue;
    }
    if (depth > 0) {
      current += ch;
      index += 1;
      continue;
    }
    if (ch === ">" || ch === "+" || ch === "~") {
      flushIfNonEmpty();
      index += 1;
      continue;
    }
    if (/\s/.test(ch)) {
      let lookahead = index;
      while (lookahead < length && /\s/.test(selector[lookahead])) {
        lookahead += 1;
      }
      const nextChar = selector[lookahead];
      const isExplicitCombinatorNeighbor = nextChar === ">" || nextChar === "+" || nextChar === "~";
      if (current.trim().length > 0 && !isExplicitCombinatorNeighbor && lookahead < length) {
        flushIfNonEmpty();
      }
      index = lookahead;
      continue;
    }
    current += ch;
    index += 1;
  }
  flushIfNonEmpty();
  return steps;
}

const LEGACY_SINGLE_COLON_PSEUDO_ELEMENTS = new Set([
  "before",
  "after",
  "first-line",
  "first-letter",
]);

/**
 * `document.querySelectorAll` throws on a trailing pseudo-element (there is
 * no element node to return), so one is stripped before a selector is used
 * to query a live render. Only the LAST component of the LAST compound
 * selector can be a pseudo-element per the CSS grammar, so a single trailing
 * strip is sufficient — anything selector-shape-relevant already precedes it.
 */
export function toQueryableSelector(selector) {
  return selector.replace(/::?([a-zA-Z-]+)\s*$/, (whole, name) => {
    if (whole.startsWith("::") || LEGACY_SINGLE_COLON_PSEUDO_ELEMENTS.has(name)) {
      return "";
    }
    return whole;
  });
}

/** Parse one stylesheet's text into `{ selectorListText, startOffset }` rule preludes. */
function ruleSelectorLists(styleText) {
  const cleaned = stripComments(styleText);
  const preludes = [];
  const segments = cleaned.split("{");
  let consumedLength = 0;
  for (let index = 0; index < segments.length - 1; index += 1) {
    const segment = segments[index];
    const preludeStart = segment.lastIndexOf("}") + 1;
    const selectorListText = segment.slice(preludeStart);
    preludes.push({
      offset: consumedLength + preludeStart,
      selectorListText,
    });
    consumedLength += segment.length + 1; // +1 for the "{" the split consumed
  }
  return preludes;
}

function lineAt(text, offset) {
  let line = 1;
  for (let index = 0; index < offset && index < text.length; index += 1) {
    if (text[index] === "\n") {
      line += 1;
    }
  }
  return line;
}

/**
 * Every combinator-bearing selector declared across the given stylesheets,
 * each located to a file and a line. An at-rule prelude (`@media (...)`) is
 * indistinguishable from a selector by this parser and would produce a
 * spurious entry, but at-rule preludes never contain `.`/`#`/element-name
 * selector syntax the caller cares about here, and — like the parent
 * checker's `definedClasses` — the actual rule selectors nested inside are
 * still reached and reported on their own preludes.
 */
export function extractCombinatorSelectors(stylesheetPaths, projectRoot) {
  const found = [];
  for (const stylesheetPath of stylesheetPaths) {
    const relativeFile = path.relative(projectRoot, stylesheetPath).split(path.sep).join("/");
    const styleText = fs.readFileSync(stylesheetPath, "utf8");
    for (const { offset, selectorListText } of ruleSelectorLists(styleText)) {
      // An at-rule prelude (`@media (...)`, `@keyframes name`, `@supports (...)`)
      // occupies the same "text before `{`" position as a real selector list,
      // but no CSS selector can begin with `@`. Its own nested rules still
      // appear as their own preludes and are still walked normally.
      if (selectorListText.trim().startsWith("@")) {
        continue;
      }
      // Tracks where the previous selector was found within selectorListText
      // so a repeated selector (rare, but legal CSS) still advances forward
      // rather than repeatedly reporting the first occurrence's line.
      let searchCursor = 0;
      for (const selector of splitSelectorList(selectorListText)) {
        const combinators = topLevelCombinators(selector);
        if (combinators.length === 0) {
          continue;
        }
        // selectorListText's leading whitespace (a blank line before a rule,
        // or the rule's own indentation) is not part of the selector, and
        // splitSelectorList's `.trim()` already dropped it from `selector` —
        // it must also be dropped here, or a rule preceded by a blank line
        // reports the blank line's line number instead of the selector's.
        const selectorOffsetWithinList = selectorListText.indexOf(selector, searchCursor);
        searchCursor = selectorOffsetWithinList + selector.length;
        found.push(
          new CombinatorSelector({
            combinators,
            file: relativeFile,
            line: lineAt(styleText, offset + selectorOffsetWithinList),
            queryableSelector: toQueryableSelector(selector),
            selector,
            steps: splitCombinatorChain(selector).map((step) => toQueryableSelector(step)),
          }),
        );
      }
    }
  }
  return found;
}

// ---------------------------------------------------------------------------
// Percentage `min-height` on a flex or grid item.
//
// A percentage `min-height` resolves against the parent's WHOLE height, as
// though the item were the parent's only child, and then refuses to shrink
// below it. Put that on a flex or grid item that shares its parent with a
// sibling and the item overflows by exactly the sibling's height, silently:
// the parent's `overflow: hidden` clips whatever sat at the bottom. An item
// that must fill its parent says so with `flex: 1 1 auto` + `min-height: 0`,
// or a `minmax(0, 1fr)` track — never with a percentage floor.
//
// The judgement below is split from its observation deliberately.
// style-selector-reachability.setup.mjs reads three plain facts off each
// rendered element (its own computed `min-height`, its parent's computed
// `display`, its own computed `position`) and decides nothing;
// `findPercentageMinHeightItemViolations` decides, and is therefore testable
// without a DOM. Reading the COMPUTED value rather than matching declarations
// is what makes the browser's own cascade the judge: a rule inside an
// unsatisfied `@container` computes to `auto` and a percentage a later rule
// overrides computes to that later value, so neither is reported.

const MIN_HEIGHT_PROPERTIES = new Set(["min-height", "min-block-size"]);
const PERCENTAGE_VALUE_PATTERN = /(^|[\s(,])-?\d+(\.\d+)?%/;

/** One authored percentage `min-height`, located precisely enough to act on. */
export class PercentageMinHeightRule {
  constructor({ file, line, property, selector, value }) {
    this.file = file;
    this.line = line;
    this.property = property;
    this.selector = selector;
    this.value = value;
    this.id = `${file}:${line}`;
  }

  /** `domains/workbench.css:26 .workbench-embedded-stack { min-height: 100% }`. */
  describe() {
    return `${this.file}:${this.line} ${this.selector} { ${this.property}: ${this.value} }`;
  }
}

/**
 * Walk `styleText`'s rules, giving `visit` each rule's prelude and the
 * declarations that rule owns itself. Depth is tracked so a rule nested inside
 * an at-rule (`@media`, `@container`) is visited on its own prelude and its
 * declarations are never attributed to the at-rule, and so a nested rule's
 * prelude is never mistaken for a declaration of its parent.
 */
function eachRule(styleText, visit) {
  const cleaned = stripComments(styleText);
  const openStack = [];
  let preludeStart = 0;
  for (let index = 0; index < cleaned.length; index += 1) {
    const character = cleaned[index];
    if (character === "{") {
      openStack.push({ blockStart: index + 1, prelude: cleaned.slice(preludeStart, index) });
      preludeStart = index + 1;
      continue;
    }
    if (character === ";") {
      preludeStart = index + 1;
      continue;
    }
    if (character !== "}") {
      continue;
    }
    const frame = openStack.pop();
    preludeStart = index + 1;
    if (frame === undefined) {
      continue;
    }
    visit({
      declarations: ownDeclarations(cleaned.slice(frame.blockStart, index), frame.blockStart),
      prelude: frame.prelude,
    });
  }
}

/**
 * The `property: value` spans a block declares itself, with the offset of each
 * property name in the enclosing text. Text belonging to a nested block — both
 * its prelude and its body — is skipped, so a nested rule's declarations are
 * never read as the outer rule's.
 */
function ownDeclarations(blockText, blockStart) {
  const declarations = [];
  let depth = 0;
  let segmentStart = 0;
  function flush(endIndex) {
    const segment = blockText.slice(segmentStart, endIndex);
    const match = /^(\s*)([-a-zA-Z]+)\s*:([^]*)$/.exec(segment);
    if (match !== null) {
      declarations.push({
        offset: blockStart + segmentStart + match[1].length,
        property: match[2],
        value: match[3].trim(),
      });
    }
  }
  for (let index = 0; index < blockText.length; index += 1) {
    const character = blockText[index];
    if (character === "{") {
      depth += 1;
      continue;
    }
    if (character === "}") {
      depth -= 1;
      if (depth === 0) {
        segmentStart = index + 1;
      }
      continue;
    }
    if (depth > 0) {
      continue;
    }
    if (character === ";") {
      flush(index);
      segmentStart = index + 1;
    }
  }
  if (depth === 0) {
    flush(blockText.length);
  }
  return declarations;
}

/**
 * Every rule across the given stylesheets that authors a percentage
 * `min-height` (or its logical spelling `min-block-size`), whatever its
 * selector. These are the candidates a render is inspected against, and the
 * source locations a report cites; whether any of them actually applies to a
 * rendered element is the browser's answer, not this parser's.
 */
export function extractPercentageMinHeightRules(stylesheetPaths, projectRoot) {
  const found = [];
  for (const stylesheetPath of stylesheetPaths) {
    const relativeFile = path.relative(projectRoot, stylesheetPath).split(path.sep).join("/");
    const styleText = fs.readFileSync(stylesheetPath, "utf8");
    eachRule(styleText, ({ declarations, prelude }) => {
      if (prelude.trim().startsWith("@")) {
        return;
      }
      for (const declaration of declarations) {
        if (
          !MIN_HEIGHT_PROPERTIES.has(declaration.property) ||
          !PERCENTAGE_VALUE_PATTERN.test(declaration.value)
        ) {
          continue;
        }
        for (const selector of splitSelectorList(prelude)) {
          found.push(
            new PercentageMinHeightRule({
              file: relativeFile,
              line: lineAt(styleText, declaration.offset),
              property: declaration.property,
              selector,
              value: declaration.value,
            }),
          );
        }
      }
    });
  }
  return found;
}

/**
 * The display values that make an element's children flex or grid ITEMS. A
 * percentage `min-height` is only the defect this file describes on an item:
 * on a normal block child the same declaration resolves against a containing
 * block that behaves as the author expects.
 */
const ITEM_PARENT_DISPLAYS = new Set(["flex", "inline-flex", "grid", "inline-grid"]);

/**
 * The invariant, applied: **a flex or grid item may not carry a percentage
 * `min-height`.** Each observation carries what the browser computed for one
 * rendered element; a violation is one whose own `min-height` computed to a
 * percentage while its parent computed to a flex or grid container.
 *
 * An out-of-flow element is excluded because it is not an item at all: an
 * absolutely-positioned or fixed child of a flex container is taken out of the
 * flex formatting context and sized against its containing block, which is the
 * case a percentage floor is written for.
 */
export function findPercentageMinHeightItemViolations(observations) {
  return observations
    .filter(
      (observation) =>
        PERCENTAGE_VALUE_PATTERN.test(observation.minHeight) &&
        ITEM_PARENT_DISPLAYS.has(observation.parentDisplay) &&
        observation.position !== "absolute" &&
        observation.position !== "fixed",
    )
    .sort(
      (left, right) =>
        left.element.localeCompare(right.element) || left.parent.localeCompare(right.parent),
    );
}
