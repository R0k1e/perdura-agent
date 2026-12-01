// @vitest-environment node
import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";

import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it } from "vitest";
import { IdentityChip } from "@/primitives/IdentityChip";
import { LedgerRow } from "@/primitives/Ledger";
import { Button } from "@/primitives/Button";
import { Select } from "@/primitives/Select";
import { SettingsGroup, SettingsRow } from "@/primitives/settingsDisplay";
import { ProductSectionHeading } from "@/shell/ProductPage";
import { useStyledPage } from "./testUtils";

// Contract for the dashboard type system. Two layers, one authority each:
//
//  - the SCALE (--type-* steps) constrains what sizes exist;
//  - the ROLE layer (--role-*-size) constrains who may use which step. Every
//    font-size declaration outside tokens.css resolves to a role token, so a
//    rule must first name what its text is before it can pick a size.
//
// tokens.css is the single authority for both layers plus the weight and
// tracking scales. These assertions read the shipped stylesheet tree directly
// so they stay valid however the individual rules are rewritten, and a
// rendered block asks the browser what representative composites actually
// compute to — the question declaration reading structurally cannot ask.

const stylesDir = fileURLToPath(new URL(".", import.meta.url));
const srcDir = join(stylesDir, "..");
const tokensFile = join(stylesDir, "tokens.css");

// Product reading roles keep body copy, controls and supporting facts readable.
const EXPECTED_SCALE: ReadonlyArray<readonly [string, number]> = [
  ["--type-meta", 13],
  ["--type-code", 13],
  ["--type-control", 15],
  ["--type-body", 15],
  ["--type-reading", 16],
  ["--type-title-sm", 16],
  ["--type-brand", 23],
  ["--type-wordmark", 44],
  ["--type-title-compact", 26],
  ["--type-title", 28],
  ["--type-title-xl", 32],
];

// The assignment layer: every semantic role and the step it resolves to, in
// definition order. A role missing here or defined beside this list fails.
const EXPECTED_ROLES: ReadonlyArray<readonly [string, string]> = [
  ["--role-brand-size", "--type-brand"],
  ["--role-wordmark-size", "--type-wordmark"],
  ["--role-display-size", "--type-title-xl"],
  ["--role-page-title-size", "--type-title"],
  ["--role-page-title-compact-size", "--type-title-compact"],
  ["--role-stat-value-size", "--type-title-sm"],
  ["--role-stat-value-compact-size", "--type-body"],
  ["--role-pane-title-size", "--type-title-sm"],
  ["--role-prose-size", "--type-body"],
  ["--role-reading-size", "--type-reading"],
  ["--role-field-size", "--type-body"],
  ["--role-section-title-size", "--type-title-sm"],
  ["--role-list-primary-size", "--type-control"],
  ["--role-control-size", "--type-control"],
  ["--role-code-size", "--type-code"],
  ["--role-meta-size", "--type-meta"],
  ["--role-note-size", "--role-meta-size"],
  ["--role-kicker-size", "--type-meta"],
  ["--role-tag-size", "--type-meta"],
  ["--role-chip-size", "--type-meta"],
  ["--role-doc-h1-size", "--type-title-xl"],
  ["--role-doc-h2-size", "--type-title"],
  ["--role-doc-h3-size", "--type-title-sm"],
  ["--role-reader-h1-size", "--type-brand"],
];

const EXPECTED_WEIGHTS: ReadonlyArray<readonly [string, number]> = [
  ["--weight-regular", 400],
  ["--weight-medium", 500],
  ["--weight-semibold", 600],
];

// Names removed by the scale and role convergences. None may survive as an
// alias, a fallback, or a reference anywhere in the application source. The
// two class names are the pre-convergence duplicates of the kicker role.
const RETIRED_NAMES: readonly string[] = [
  "--type-nano",
  "--type-micro",
  "--type-group-title",
  "--type-label",
  "--type-lead",
  "--type-subtitle",
  "--type-pane-title",
  "--type-section-title",
  "--type-page-title",
  "--weight-extrabold",
  "section-kicker",
  "eyebrow",
];

const collectFiles = (directory: string): readonly string[] =>
  readdirSync(directory).flatMap((entry) => {
    const path = join(directory, entry);
    if (statSync(path).isDirectory()) {
      return collectFiles(path);
    }
    return [path];
  });

const read = (path: string): string => readFileSync(path, { encoding: "utf-8" });

const relative = (path: string): string => path.slice(srcDir.length + 1);

const sourceFiles = collectFiles(srcDir);
const styleFiles = sourceFiles.filter((path) => path.endsWith(".css") && !relative(path).startsWith("vendor/"));

const typeDefinitionPattern = /(--type-[a-z0-9-]+)\s*:\s*([^;}]+)/g;
const roleDefinitionPattern = /(--role-[a-z0-9-]+-size)\s*:\s*([^;}]+)/g;
const weightDefinitionPattern = /(--weight-[a-z0-9-]+)\s*:\s*([^;}]+)/g;
const typeReferencePattern = /var\(\s*(--type-[a-z0-9-]+)\s*\)/g;
const roleReferencePattern = /var\(\s*(--role-[a-z0-9-]+)\s*\)/g;
const fontSizeValuePattern = /font-size\s*:\s*([^;}]+)/g;
const fontWeightValuePattern = /font-weight\s*:\s*([^;}]+)/g;
const letterSpacingValuePattern = /letter-spacing\s*:\s*([^;}]+)/g;

const matchAll = (text: string, pattern: RegExp): readonly RegExpMatchArray[] =>
  [...text.matchAll(new RegExp(pattern.source, pattern.flags))];

const lineOf = (text: string, index: number | undefined): number =>
  text.slice(0, index).split("\n").length;

const tokenDefinitions = new Map(
  matchAll(read(tokensFile), typeDefinitionPattern).map((match) => [
    match[1],
    match[2].trim(),
  ]),
);

const roleDefinitions = new Map(
  matchAll(read(tokensFile), roleDefinitionPattern).map((match) => [
    match[1],
    match[2].trim(),
  ]),
);

const weightDefinitions = new Map(
  matchAll(read(tokensFile), weightDefinitionPattern).map((match) => [
    match[1],
    match[2].trim(),
  ]),
);

const scalePx = new Map(EXPECTED_SCALE);

// Resolves a role token to its pixel size through the scale, or NaN when
// either level of the chain is broken (asserted separately).
const rolePx = (role: string): number => {
  const definition = roleDefinitions.get(role);
  if (definition === undefined) {
    return Number.NaN;
  }
  const step = /^var\(\s*(--type-[a-z0-9-]+)\s*\)$/u.exec(definition);
  if (step === null) {
    return Number.NaN;
  }
  return scalePx.get(step[1]) ?? Number.NaN;
};

describe("type scale token definitions", () => {
  it("defines exactly the product reading steps as literal pixel values", () => {
    expect([...tokenDefinitions.entries()]).toEqual(
      EXPECTED_SCALE.map(([token, px]) => [token, `${px}px`]),
    );
  });

  it("declares no step with clamp() or a viewport-relative unit", () => {
    const fluid = [...tokenDefinitions.entries()].filter(([, value]) =>
      /clamp\(|\d(?:vw|vh|vmin|vmax)\b/.test(value),
    );

    expect(fluid).toEqual([]);
  });

  it("is the only file that defines a --type-* custom property", () => {
    const otherDefiners = styleFiles
      .filter((path) => path !== tokensFile)
      .filter((path) => typeDefinitionPattern.test(read(path)))
      .map(relative);

    expect(otherDefiners).toEqual([]);
  });

  it("defines exactly the four surviving weights as literal values", () => {
    expect([...weightDefinitions.entries()]).toEqual(
      EXPECTED_WEIGHTS.map(([token, value]) => [token, `${value}`]),
    );
  });
});

describe("typography role definitions", () => {
  it("defines exactly the expected roles, each resolving to a scale step", () => {
    expect([...roleDefinitions.entries()]).toEqual(
      EXPECTED_ROLES.map(([role, step]) => [role, `var(${step})`]),
    );
  });

  it("is the only file that defines a --role-* custom property", () => {
    const otherDefiners = styleFiles
      .filter((path) => path !== tokensFile)
      .filter((path) => roleDefinitionPattern.test(read(path)))
      .map(relative);

    expect(otherDefiners).toEqual([]);
  });

  // The hierarchy the roles encode, stated as an order so a future value edit
  // cannot silently invert a relationship the UI depends on. Equal-size pairs
  // are the weight-dominance seams asserted again in the rendered block.
  it("keeps the role partial order monotonic", () => {
    const orderings: ReadonlyArray<
      readonly [string, string, "above" | "at-least"]
    > = [
      ["--role-display-size", "--role-page-title-size", "above"],
      ["--role-page-title-size", "--role-stat-value-size", "at-least"],
      ["--role-stat-value-size", "--role-pane-title-size", "at-least"],
      ["--role-pane-title-size", "--role-prose-size", "at-least"],
      ["--role-reading-size", "--role-prose-size", "above"],
      ["--role-prose-size", "--role-field-size", "at-least"],
      ["--role-pane-title-size", "--role-section-title-size", "at-least"],
      ["--role-section-title-size", "--role-meta-size", "at-least"],
      ["--role-section-title-size", "--role-list-primary-size", "at-least"],
      ["--role-section-title-size", "--role-control-size", "at-least"],
      ["--role-list-primary-size", "--role-meta-size", "above"],
      ["--role-meta-size", "--role-kicker-size", "at-least"],
      ["--role-meta-size", "--role-tag-size", "at-least"],
      ["--role-meta-size", "--role-chip-size", "at-least"],
      ["--role-doc-h1-size", "--role-doc-h2-size", "above"],
      ["--role-doc-h2-size", "--role-doc-h3-size", "above"],
    ];
    const violations = orderings.filter(([upper, lower, relation]) => {
      const upperPx = rolePx(upper);
      const lowerPx = rolePx(lower);
      if (Number.isNaN(upperPx) || Number.isNaN(lowerPx)) {
        return true;
      }
      return relation === "above" ? upperPx <= lowerPx : upperPx < lowerPx;
    });

    expect(violations).toEqual([]);
  });
});

describe("declaration integrity", () => {
  it("resolves every var(--type-*) reference to a surviving step", () => {
    const surviving = new Set(EXPECTED_SCALE.map(([token]) => token));
    const dangling = sourceFiles.flatMap((path) =>
      matchAll(read(path), typeReferencePattern)
        .map((match) => match[1])
        .filter((token) => !surviving.has(token))
        .map((token) => `${relative(path)}: ${token}`),
    );

    expect(dangling).toEqual([]);
  });

  it("resolves every var(--role-*) reference to a defined role", () => {
    const dangling = sourceFiles.flatMap((path) =>
      matchAll(read(path), roleReferencePattern)
        .map((match) => match[1])
        .filter((token) => !roleDefinitions.has(token))
        .map((token) => `${relative(path)}: ${token}`),
    );

    expect(dangling).toEqual([]);
  });

  it("mentions no retired name anywhere in the source tree", () => {
    const testFile = fileURLToPath(import.meta.url);
    const residue = sourceFiles
      .filter((path) => path !== testFile)
      .flatMap((path) => {
        const text = read(path);
        return RETIRED_NAMES.filter((name) =>
          // A retired name must not appear even as a prefix-free substring;
          // `--type-title` is deliberately absent from the retired list so
          // `--type-title-sm` and `--type-title-xl` are never false positives.
          new RegExp(`${name}(?![a-z0-9-])`).test(text),
        ).map((name) => `${relative(path)}: ${name}`);
      });

    expect(residue).toEqual([]);
  });

  // The role layer's enforcement point. Deliberately stated over the *value*
  // of every font-size rather than as a search for known-bad spellings: the
  // only admitted shape is a role token, which itself must resolve to a scale
  // step (asserted above), so a declaration can neither reach the scale
  // directly nor invent a size beside it.
  it("resolves every font-size declaration to a defined role token", () => {
    const offRole = styleFiles.flatMap((path) => {
      const text = read(path);
      return matchAll(text, fontSizeValuePattern).flatMap((match) => {
        const value = match[1].trim();
        const role = /^var\(\s*(--role-[a-z0-9-]+-size)\s*\)$/u.exec(value);
        if (role !== null && roleDefinitions.has(role[1])) {
          return [];
        }
        return [
          `${relative(path)}:${lineOf(text, match.index)}: font-size: ${value}`,
        ];
      });
    });

    expect(offRole).toEqual([]);
  });

  it("resolves every font-weight declaration to a weight token", () => {
    const offScale = styleFiles
      .filter((path) => path !== tokensFile)
      .flatMap((path) => {
        const text = read(path);
        return matchAll(text, fontWeightValuePattern).flatMap((match) => {
          const value = match[1].trim();
          if (value === "inherit") {
            return [];
          }
          const token = /^var\(\s*(--weight-[a-z0-9-]+)\s*\)$/u.exec(value);
          if (token !== null && weightDefinitions.has(token[1])) {
            return [];
          }
          return [
            `${relative(path)}:${lineOf(text, match.index)}: font-weight: ${value}`,
          ];
        });
      });

    expect(offScale).toEqual([]);
  });

  it("resolves every letter-spacing declaration to a tracking token or zero", () => {
    const trackingDefinitions = new Set(
      matchAll(read(tokensFile), /(--tracking-[a-z0-9-]+)\s*:/g).map(
        (match) => match[1],
      ),
    );
    const offScale = styleFiles
      .filter((path) => path !== tokensFile)
      .flatMap((path) => {
        const text = read(path);
        return matchAll(text, letterSpacingValuePattern).flatMap((match) => {
          const value = match[1].trim();
          if (value === "0" || value === "normal") {
            return [];
          }
          const token = /^var\(\s*(--tracking-[a-z0-9-]+)\s*\)$/u.exec(value);
          if (token !== null && trackingDefinitions.has(token[1])) {
            return [];
          }
          return [
            `${relative(path)}:${lineOf(text, match.index)}: letter-spacing: ${value}`,
          ];
        });
      });

    expect(offScale).toEqual([]);
  });
});

// Resolves the `@import` barrel in its declared order, so the fixtures below
// cascade exactly as the shipped application does rather than as a hand-picked
// subset. A file added to the barrel is covered without touching this test.

interface ComputedText {
  readonly size: number;
  readonly weight: number;
  readonly transform: string;
}

interface RenderedComposites {
  readonly sidebar: Readonly<Record<string, ComputedText>>;
  readonly card: Readonly<Record<string, ComputedText>>;
  readonly ledger: Readonly<Record<string, ComputedText>>;
  readonly pluginRegion: Readonly<Record<string, ComputedText>>;
  readonly tags: Readonly<Record<string, ComputedText>>;
  readonly chips: Readonly<Record<string, ComputedText>>;
  readonly kicker: ComputedText;
  readonly metaPx: number;
}

// Dominance per the role contract: strictly larger, or equal size and
// strictly heavier. A heading may never sit below the content it leads.
const dominates = (heading: ComputedText, content: ComputedText): boolean =>
  heading.size > content.size ||
  (heading.size === content.size && heading.weight > content.weight);

// Representative composites rendered against the shipped barrel: the seams
// where the pre-convergence tree inverted (sidebar Jobs list, inspector card,
// ledger) and the families whose uniformity is the role contract (tags,
// chips, kicker). Class names are the app's real ones, so a domain rule that
// drifts off its role is caught here even though the declaration assertions
// cannot see which role a selector meant to claim.
//
// The sidebar is one row grid, one type role for every row: a Job row (`JobsNav.tsx`'s
// `.sidebar-row-label`) and the collapsed Archived folder's own row
// (`SidebarFolder.tsx`, built on the same `SidebarRow.tsx`) share the list
// role rather than the folder taking the smaller kicker role a group label
// does — a folder is a row, not a heading.
const COMPOSITE_FIXTURE = `
        <div id="root">
          <button class="sidebar-row" type="button">
            <span class="sidebar-row-label" id="sidebar-row">Job</span>
          </button>
          <button class="sidebar-row" type="button">
            <span class="sidebar-row-label" id="sidebar-folder">Archived</span>
          </button>
          ${renderToStaticMarkup(createElement(Row, { align: "center", gap: "normal", className: "sidebar-group-label", dangerouslySetInnerHTML: { __html: `<span id="sidebar-group-label">Jobs</span>` } }))}
          ${renderToStaticMarkup(createElement(Grid, { columns: "single", as: "section", className: "task-canvas-card", dangerouslySetInnerHTML: { __html: `
            <h3 id="card-heading">Agent Result</h3>
          ` } }))}
          <div id="ledger-heading">${renderToStaticMarkup(createElement(ProductSectionHeading, { title: "Work Items" }))}</div>
          <section class="plugin-capability-section">
            ${renderToStaticMarkup(createElement(Grid<"header">, { columns: "implicit", gap: "loose", as: "header", className: "plugin-capability-section-head", dangerouslySetInnerHTML: { __html: `
              ${renderToStaticMarkup(createElement(Row<"h4">, { align: "center", gap: "normal", as: "h4", className: "plugin-capability-section-title", id: "plugin-section-title", dangerouslySetInnerHTML: { __html: `Tools` } }))}
              ${renderToStaticMarkup(createElement(Text, { role: "metadata", className: "perdura-text-metadata", id: "plugin-section-count", dangerouslySetInnerHTML: { __html: `5` } }))}
            ` } }))}
            ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "0", as: "ul", className: "plugin-capability-item-list", dangerouslySetInnerHTML: { __html: `
              <li class="plugin-capability-item">
                ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", align: "baseline", gap: "loose", className: "plugin-capability-item-summary", dangerouslySetInnerHTML: { __html: `
                  <span class="perdura-disclosure-caret"><svg width="12" height="12"></svg></span>
                  ${renderToStaticMarkup(createElement(Cluster, { wrap: "nowrap", align: "baseline", gap: "normal", as: "span", className: "plugin-capability-item-name", dangerouslySetInnerHTML: { __html: `<code id="plugin-row-name">memory.read</code>` } }))}
                  ${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-item-description", id: "plugin-row-description", dangerouslySetInnerHTML: { __html: `Read one entry.` } }))}
                ` } }))}
              </li>
            ` } }))}
          </section>
          <div id="ledger-row">${renderToStaticMarkup(createElement(LedgerRow, { className: "", marker: null, metadata: null, onClick: () => undefined, primary: "Greet the user", selected: false }))}</div>
          <span class="badge" id="tag-badge">Waiting</span>
          <span class="badge is-wait" id="tag-badge-wait">Waiting</span>
          ${renderToStaticMarkup(createElement(Text, { role: "tag", tone: "tertiary", weight: "regular", className: "step-status-state", id: "tag-status" }, "Completed"))}
          ${renderToStaticMarkup(createElement(Text, { role: "tag", weight: "regular", className: "workbench-ledger-state", id: "tag-ledger-state" }, "Done"))}
          <span class="chip" id="chip-base">value</span>
          <div id="chip-identity">${renderToStaticMarkup(createElement(IdentityChip, { value: "id", copyable: false }))}</div>
          <span class="kicker" id="kicker">Group</span>
        </div>
      `;

// Every caps label the fixture carries, which is every family the caps token
// governs: the tag family, and the kicker that stands alone.
const CAPS_SELECTORS = [
  "#tag-badge",
  "#tag-badge-wait",
  "#tag-status",
  "#tag-ledger-state",
  "#kicker",
  "#sidebar-group-label",
] as const;

describe("rendered hierarchy and family uniformity", () => {
  const renderPage = useStyledPage();
  let composites: RenderedComposites;

  beforeAll(async () => {
    const page = await renderPage({
      viewport: { height: 900, width: 1440 },
      markup: COMPOSITE_FIXTURE,
    });

    composites = await page.evaluate(() => {
      const computed = (selector: string) => {
        const element = document.querySelector(selector);
        if (element === null) {
          throw new Error(`Rendered composite fixture is missing ${selector}`);
        }
        const style = getComputedStyle(element);
        return {
          size: Number.parseFloat(style.fontSize),
          weight: Number.parseFloat(style.fontWeight),
          transform: style.textTransform,
        };
      };
      const rootStyle = getComputedStyle(document.documentElement);
      return {
        sidebar: {
          row: computed("#sidebar-row"),
          folder: computed("#sidebar-folder"),
          groupLabel: computed("#sidebar-group-label"),
        },
        card: {
          heading: computed("#card-heading"),
        },
        ledger: {
          heading: computed("#ledger-heading h2"),
          row: computed("#ledger-row .workbench-ledger-primary"),
        },
        pluginRegion: {
          sectionTitle: computed("#plugin-section-title"),
          count: computed("#plugin-section-count"),
          rowName: computed("#plugin-row-name"),
          rowDescription: computed("#plugin-row-description"),
        },
        tags: {
          badge: computed("#tag-badge"),
          badgeWait: computed("#tag-badge-wait"),
          status: computed("#tag-status"),
          ledgerState: computed("#tag-ledger-state"),
        },
        chips: {
          base: computed("#chip-base"),
          identity: computed("#chip-identity .identity-chip"),
        },
        kicker: computed("#kicker"),
        metaPx: Number.parseFloat(rootStyle.getPropertyValue("--type-meta")),
      };
      });
  }, 60_000);

  // The sidebar uses exactly four type
  // roles — a folder row (the Archived toggle) is a row, not a heading, so it
  // shares the list role with every other row rather than the group label's
  // smaller kicker role.
  it("keeps a sidebar Job row and the Archived folder row on the same list role", () => {
    const { row, folder } = composites.sidebar;

    expect({ row: row.size, folder: folder.size }).toEqual({ row: row.size, folder: row.size });
  });

  // The sidebar's own four roles, and no fifth: the product name at the pane
  // title role, every row at the list role, a group label ("Jobs", "System")
  // strictly smaller at the kicker role, and chips/badges (asserted below,
  // "renders every data chip at the meta step") at the chip role — which
  // resolves to the same scale step as the kicker one, distinguished only by
  // transform.
  it("keeps the sidebar's group label strictly smaller than a row, at the kicker role", () => {
    const { row, groupLabel } = composites.sidebar;

    expect(groupLabel.size).toBeLessThan(row.size);
    expect(groupLabel.size).toBe(composites.metaPx);
    expect(groupLabel.transform).toBe("uppercase");
  });

  it("renders every heading dominant over the content it introduces", () => {
    const seams: ReadonlyArray<readonly [string, ComputedText, ComputedText]> = [
      ["ledger", composites.ledger.heading, composites.ledger.row],
    ];
    const inverted = seams
      .filter(([, heading, content]) => !dominates(heading, content))
      .map(
        ([name, heading, content]) =>
          `${name}: ${heading.size}/${heading.weight} does not dominate ${content.size}/${content.weight}`,
      );

    expect(inverted).toEqual([]);
  });

  // Weight dominance is enough where a heading sits directly on the content it
  // leads. It is not enough for a region a reader scans: the plugin detail page
  // put its section titles, its row descriptions and its notes all on one step,
  // and a page with one size and two weights reads as an undifferentiated field
  // of small text however correct each rule is. The region's own structure has
  // to be visible before any of it is read, so its title takes a step of its
  // own.
  it("gives the plugin detail region a size ladder, not one step and two weights", () => {
    const { sectionTitle, rowName, rowDescription, count } = composites.pluginRegion;
    const inverted = [
      sectionTitle.size > rowName.size
        ? null
        : `section title ${sectionTitle.size} does not lead its rows ${rowName.size}`,
      dominates(rowName, rowDescription)
        ? null
        : `row name ${rowName.size}/${rowName.weight} does not dominate its description ${rowDescription.size}/${rowDescription.weight}`,
      count.size <= rowDescription.size
        ? null
        : `count ${count.size} outranks the description ${rowDescription.size}`,
    ].filter((problem) => problem !== null);

    expect(inverted).toEqual([]);
  });

  it("renders every status tag at the meta step, regular, uppercase", () => {
    const offFamily = Object.entries(composites.tags)
      .filter(
        ([, tag]) =>
          tag.size !== composites.metaPx ||
          tag.weight !== 400 ||
          tag.transform !== "uppercase",
      )
      .map(([name, tag]) => `${name}: ${tag.size}/${tag.weight}/${tag.transform}`);

    expect(offFamily).toEqual([]);
  });

  it("renders every data chip at the meta step, semibold, untransformed", () => {
    const offFamily = Object.entries(composites.chips)
      .filter(
        ([, chip]) =>
          chip.size !== composites.metaPx ||
          chip.weight !== 600 ||
          chip.transform !== "none",
      )
      .map(([name, chip]) => `${name}: ${chip.size}/${chip.weight}/${chip.transform}`);

    expect(offFamily).toEqual([]);
  });

  it("renders the kicker at the meta step, regular, uppercase", () => {
    expect({
      size: composites.kicker.size,
      weight: composites.kicker.weight,
      transform: composites.kicker.transform,
    }).toEqual({ size: composites.metaPx, weight: 400, transform: "uppercase" });
  });

  // Caps is a Latin device. In a document set in a script without case it
  // reaches only the product terms the copy keeps in English — Task, Step,
  // Handle — and rewrites exactly those, which reads as half-translated copy
  // rather than as typography. The label's step is its role and does not
  // move; only the transform does, and only because the language did. The
  // sidebar group label is the one declared exception to "moves nothing
  // else" (SIDEBAR-ENTRY-005,
  // shell.css's `.sidebar-group-label:lang(zh-CN)`): its own weight is
  // *also* set for a Latin small heading (semibold, tracked against
  // capitals it no longer has) and reads heavy on two untracked CJK
  // characters, so it drops one step alongside the transform. Every other
  // caps label in the family keeps size, weight, and transform apart —
  // moving only the one this rule is actually about.
  it("drops caps in a Chinese document, and moves nothing else", async () => {
    const page = await renderPage({
      viewport: { height: 900, width: 1440 },
      markup: COMPOSITE_FIXTURE,
    });
    const read = () =>
      page.evaluate(
        (selectors) =>
          selectors.map((selector) => {
            const element = document.querySelector(selector);
            if (element === null) {
              throw new Error(`Caps fixture is missing ${selector}`);
            }
            const style = getComputedStyle(element);
            return {
              selector,
              size: style.fontSize,
              transform: style.textTransform,
              weight: style.fontWeight,
            };
          }),
        CAPS_SELECTORS,
      );

    const english = await read();
    await page.evaluate(() => {
      document.documentElement.lang = "zh-CN";
    });
    const chinese = await read();

    expect(
      english.filter((label) => label.transform !== "uppercase").map((l) => l.selector),
    ).toEqual([]);
    expect(
      chinese.filter((label) => label.transform !== "none").map((l) => l.selector),
    ).toEqual([]);
    expect(chinese.map(({ selector, size, weight }) => ({ selector, size, weight }))).toEqual(
      english.map(({ selector, size, weight }) => ({ selector, size, weight })),
    );
  }, 60_000);
});

interface RenderedForm {
  readonly values: Readonly<Record<string, ComputedText>>;
  readonly action: ComputedText;
  readonly toolbarSelects: Readonly<Record<string, ComputedText>>;
  readonly caretOffsets: Readonly<Record<string, number>>;
  readonly fieldPx: number;
  readonly controlPx: number;
}

// A form row states one value; the element that states it is an implementation
// choice. Read-only text, a text input, a native select and the combobox that
// reaches the select affordance through a button are all the same kind of thing
// to a reader scanning a column of settings, so they must type identically —
// the pre-convergence page mixed 16/400 and 14/600 down a single column because
// `.select__control` and `.btn` each claimed the action role over `.field`.
//
// Actions are the deliberate exception: a button that *does* something rather
// than showing a value keeps `--role-control-size`, which is what the role layer
// separates the two names for. Toolbar selects are chrome for the same reason,
// and that difference is asserted here too so removing the rule that produces it
// cannot pass unnoticed.
// Sourced from the real primitives rather than hand-typed, per this suite's own
// fixture-authorship rule (styles/visualAuthorityConvergence.test.ts): `settings-group`,
// `settings-group-body`, `setting-row`, `setting-row-label` and `setting-control` are
// SettingsGroup/SettingsRow's own composition (src/primitives/settingsDisplay.tsx); the
// select wrapper/control/caret classes are the shared `Select` primitive's
// (src/primitives/Select.tsx) — the single authority every constrained-choice
// picker in the Dashboard renders through, including the Provider field this
// fixture used to hand-reproduce from ModelRegistryEditor.tsx's own now-deleted
// `DropdownSelectField`.
function settingsFormRow(key: string, label: string, control: ReactNode) {
  return createElement(SettingsRow, { children: control, key, label });
}

function settingsFormMarkup(): string {
  return renderToStaticMarkup(
    createElement(SettingsGroup, {
      children: [
        settingsFormRow(
          "readonly",
          "Runtime directory",
          createElement(
            "code",
            { className: "field field--readonly", id: "value-readonly" },
            "/var/lib/perdura",
          ),
        ),
        settingsFormRow(
          "input",
          "User timezone",
          createElement("input", {
            className: "field",
            defaultValue: "Asia/Shanghai",
            id: "value-input",
          }),
        ),
        settingsFormRow(
          "select",
          "Agent language",
          createElement("div", { id: "value-select-field", style: { display: "contents" } }, createElement(Select, {
            ariaLabel: "Agent language",
            emptyOptionsMessage: "Agent language",
            onChange: () => {},
            options: [{ label: "English", value: "en" }],
            placeholder: "Agent language",
            value: "en",
          })),
        ),
        settingsFormRow(
          "combo",
          "Provider",
          createElement("div", { id: "value-combo-field", style: { display: "contents" } }, createElement(Select, {
            ariaLabel: "Provider",
            emptyOptionsMessage: "Provider",
            onChange: () => {},
            options: [{ label: "Anthropic", value: "anthropic" }],
            placeholder: "Provider",
            value: "anthropic",
          })),
        ),
        settingsFormRow(
          "action",
          "Setup",
          createElement(Button, {
            children: "Open setup",
            id: "settings-action",
            type: "button",
            variant: "secondary",
          }),
        ),
      ],
      title: "Runtime",
    }),
  );
}

function toolbarFilterMarkup(): string {
  return renderToStaticMarkup(
    createElement("div", { id: "toolbar-filter-field", style: { display: "contents" } }, createElement(Select, {
      emptyOptionsMessage: "Domain",
      label: "Domain",
      onChange: () => {},
      options: [{ label: "All", value: "all" }],
      placeholder: "Domain",
      value: "all",
    })),
  );
}

describe("settings form value typography", () => {
  const renderPage = useStyledPage();
  let form: RenderedForm;

  beforeAll(async () => {
    const page = await renderPage({
      viewport: { height: 900, width: 1440 },
      markup: `
        <div id="root">
          <span id="field-size-probe" style="font-size: var(--role-field-size)">probe</span>
          <span id="control-size-probe" style="font-size: var(--role-control-size)">probe</span>
          ${settingsFormMarkup()}
          <div>${toolbarFilterMarkup()}</div>
        </div>
      `,
    });

    form = await page.evaluate(() => {
      const computed = (selector: string) => {
        const element = document.querySelector(selector);
        if (element === null) {
          throw new Error(`Settings form fixture is missing ${selector}`);
        }
        const style = getComputedStyle(element);
        return {
          size: Number.parseFloat(style.fontSize),
          weight: Number.parseFloat(style.fontWeight),
          transform: style.textTransform,
        };
      };
      const centreOffset = (caret: string, control: string): number => {
        const caretBox = document.querySelector(caret)?.getBoundingClientRect();
        const controlBox = document.querySelector(control)?.getBoundingClientRect();
        if (caretBox === undefined || controlBox === undefined) {
          throw new Error(`Settings form fixture is missing ${caret} or ${control}`);
        }
        return (
          caretBox.top +
          caretBox.height / 2 -
          (controlBox.top + controlBox.height / 2)
        );
      };
      return {
        values: {
          readonly: computed("#value-readonly"),
          input: computed("#value-input"),
          select: computed("#value-select-field .select__control"),
          combobox: computed("#value-combo-field .select__control"),
        },
        action: computed("#settings-action"),
        toolbarSelects: {
          filter: computed("#toolbar-filter-field .select__control"),
        },
        // Select (src/primitives/Select.tsx) does not accept an id for its own
        // caret icon, so the fixture above no longer hand-types one; the caret
        // is instead the trigger's next sibling in the primitive's own markup
        // (inside `.select-control-wrap`), which is exactly what its real
        // output guarantees, for both the labeled and unlabeled composition.
        caretOffsets: {
          formSelect: centreOffset("#value-select-field .select__caret", "#value-select-field .select__control"),
          toolbarSelect: centreOffset("#toolbar-filter-field .select__caret", "#toolbar-filter-field .select__control"),
        },
        fieldPx: computed("#field-size-probe").size,
        controlPx: computed("#control-size-probe").size,
      };
      });
  }, 60_000);

  it("renders every value control in a settings row at the field role, regular", () => {
    const offFamily = Object.entries(form.values)
      .filter(
        ([, value]) => value.size !== form.fieldPx || value.weight !== 400,
      )
      .map(([name, value]) => `${name}: ${value.size}/${value.weight}`);

    expect(offFamily).toEqual([]);
  });

  it("keeps a settings action button on the control role", () => {
    expect({ size: form.action.size, weight: form.action.weight }).toEqual({
      size: form.controlPx,
      weight: 500,
    });
  });

  it("renders toolbar selects on the control role, distinct from form selects", () => {
    const { select } = form.values;
    const offToolbar = Object.entries(form.toolbarSelects).flatMap(
      ([name, toolbar]) => {
        if (toolbar.size !== form.controlPx || toolbar.weight !== 600) {
          return [`${name}: ${toolbar.size}/${toolbar.weight} is off the control role`];
        }
        if (toolbar.size === select.size && toolbar.weight === select.weight) {
          return [`${name}: ${toolbar.size}/${toolbar.weight} is indistinct from the form select`];
        }
        return [];
      },
    );

    expect(offToolbar).toEqual([]);
  });

  // The select's height is a function of its type size, so its caret's placement
  // is downstream of the role it takes. Stated as geometry because a caret two
  // pixels low reads as sloppy and is invisible to every declaration assertion.
  it("keeps the select caret centred on its control at either select role", () => {
    const uncentred = Object.entries(form.caretOffsets)
      .filter(([, offset]) => Math.abs(offset) > 0.5)
      .map(([name, offset]) => `${name}: caret sits ${offset.toFixed(2)}px off centre`);

    expect(uncentred).toEqual([]);
  });
});

interface RenderedBaseline {
  readonly bodyToken: string;
  readonly body: string;
  readonly unstyledParagraph: string;
  readonly unstyledDiv: string;
  readonly controls: Readonly<Record<string, string>>;
  readonly definedSteps: readonly string[];
}

describe("type scale rendered baseline", () => {
  const renderPage = useStyledPage();
  let baseline: RenderedBaseline;

  beforeAll(async () => {
    const page = await renderPage({
      viewport: { height: 900, width: 1440 },
      markup: `
        <div id="root">
          <p>Unstyled prose inheriting whatever the baseline turns out to be</p>
          <div>Unstyled container text</div>
          <span id="body-token-probe" style="font-size: var(--type-body)">probe</span>
          <input id="probe-input" value="value" />
          <textarea id="probe-textarea">value</textarea>
          <select id="probe-select"><option>value</option></select>
          <button id="probe-button" type="button">value</button>
        </div>
      `,
    });

    baseline = await page.evaluate(() => {
      const sizeOf = (selector: string): string => {
        const element = document.querySelector(selector);
        if (element === null) {
          throw new Error(`Type scale baseline fixture is missing ${selector}`);
        }
        return getComputedStyle(element).fontSize;
      };
      const rootStyle = getComputedStyle(document.documentElement);
      const steps = [
        "--type-meta",
        "--type-code",
        "--type-body",
        "--type-title-sm",
        "--type-title",
        "--type-title-xl",
      ];
      return {
        bodyToken: sizeOf("#body-token-probe"),
        body: getComputedStyle(document.body).fontSize,
        unstyledParagraph: sizeOf("#root p"),
        unstyledDiv: sizeOf("#root div"),
        controls: {
          input: sizeOf("#probe-input"),
          textarea: sizeOf("#probe-textarea"),
          select: sizeOf("#probe-select"),
          button: sizeOf("#probe-button"),
        },
        definedSteps: steps.map((step) => rootStyle.getPropertyValue(step).trim()),
      };
      });
  }, 60_000);

  // The assertion the predecessor contract could not make. Both sides are read
  // from the live render, so it states agreement between the token layer and the
  // platform rather than restating a literal that both happen to equal.
  it("renders text carrying no font-size at the body token's size", () => {
    expect({
      body: baseline.body,
      paragraph: baseline.unstyledParagraph,
      div: baseline.unstyledDiv,
    }).toEqual({
      body: baseline.bodyToken,
      paragraph: baseline.bodyToken,
      div: baseline.bodyToken,
    });
  });

  it("renders every form control at the body size", () => {
    expect(baseline.controls).toEqual({
      input: baseline.bodyToken,
      textarea: baseline.bodyToken,
      select: baseline.bodyToken,
      button: baseline.bodyToken,
    });
  });

  it("renders unstyled text at a size the scale names", () => {
    expect(baseline.definedSteps).toContain(baseline.unstyledParagraph);
  });
});

// The stylesheet-only app theme is served as `/dashboard/theme.css`. An unsized
// heading uses the user agent's em multiple of the body size. This is neither a step of
// the scale nor guaranteed to stay below the heading above it — h2 at 1.5em once
// rendered larger than the h1 it sat under. Asserted through a render because
// that defect is invisible to any reading of the declarations.
describe("plugin theme heading ladder", () => {
  let ladder: {
    readonly body: number;
    readonly headings: readonly number[];
    readonly steps: readonly number[];
  };

  const renderPage = useStyledPage();

  beforeAll(async () => {
    const page = await renderPage({
      viewport: { height: 900, width: 1440 },
      stylesheet: "plugin-theme",
      markup: `
        <main>
          <h1>Page</h1>
          <h2>Section</h2>
          <h3>Subsection</h3>
          <p>Prose the headings introduce.</p>
        </main>
      `,
    });
    ladder = await page.evaluate(() => {
      const px = (selector: string): number => {
        const element = document.querySelector(selector);
        if (element === null) {
          throw new Error(`Plugin theme fixture is missing ${selector}`);
        }
        return Number.parseFloat(getComputedStyle(element).fontSize);
      };
      const rootStyle = getComputedStyle(document.documentElement);
      return {
        body: px("main p"),
        headings: [px("main h1"), px("main h2"), px("main h3")],
        steps: [
          "--type-meta",
          "--type-code",
          "--type-body",
          "--type-title-sm",
          "--type-title",
          "--type-title-xl",
        ].map((step) => Number.parseFloat(rootStyle.getPropertyValue(step))),
      };
      });
  }, 60_000);

  it("renders every heading at a step the scale names", () => {
    const offScale = ladder.headings.filter((size) => !ladder.steps.includes(size));

    expect(offScale).toEqual([]);
  });

  it("orders the headings strictly above the prose they introduce", () => {
    const [h1, h2, h3] = ladder.headings;
    const misordered = [
      h1 > h2 ? null : `h1 ${h1} does not lead h2 ${h2}`,
      h2 > h3 ? null : `h2 ${h2} does not lead h3 ${h3}`,
      h3 > ladder.body ? null : `h3 ${h3} does not lead prose ${ladder.body}`,
    ].filter((problem) => problem !== null);

    expect(misordered).toEqual([]);
  });
});

describe("Host and Plugin capsule parity", () => {
  const renderPage = useStyledPage();

  it("computes one chip and badge geometry for both public class contracts", async () => {
    const page = await renderPage({
      viewport: { height: 400, width: 800 },
      // Bare `chip` (like `badge` two lines below, which check:dead-style does not
      // flag) is applied ad hoc by many domain components — src/domains/plugins,
      // src/domains/observability, src/domains/workbench all hand-type it directly
      // on a `<span>` — never composed by a primitive's own className logic; Button's
      // `chip` variant renders `btn btn--chip`, never bare `chip`. check:dead-style's
      // "owned by Button" attribution is its own false positive: its registry scans
      // ALL quoted text in a primitive file, and `"chip"` is a `ButtonVariant` type
      // literal in Button.tsx, not an emitted class. No primitive owns this token, so
      // there is nothing to render here.
      markup: `
        <span class="chip" id="host-chip">value</span>
        <span class="pl-chip" id="plugin-chip">value</span>
        <span class="badge is-wait" id="host-badge">waiting</span>
        <span class="pl-badge pl-badge--warn" id="plugin-badge">waiting</span>
        <span class="badge is-done" id="host-badge-done">done</span>
        <span class="pl-badge pl-badge--done" id="plugin-badge-done">done</span>
        <span class="chip is-done" id="host-chip-done">done</span>
        <span class="pl-chip pl-chip--done" id="plugin-chip-done">done</span>
      `,
    });
    const geometry = await page.evaluate(() => {
      const read = (id: string) => {
        const element = document.getElementById(id);
        if (element === null) {
          throw new Error(`Capsule fixture is missing ${id}`);
        }
        const style = getComputedStyle(element);
        return {
          borderRadius: style.borderRadius,
          fontSize: style.fontSize,
          fontWeight: style.fontWeight,
          paddingBlock: `${style.paddingTop}/${style.paddingBottom}`,
          paddingInline: `${style.paddingLeft}/${style.paddingRight}`,
        };
      };
      return {
        hostBadge: read("host-badge"),
        hostBadgeDone: read("host-badge-done"),
        hostChip: read("host-chip"),
        hostChipDone: read("host-chip-done"),
        pluginBadge: read("plugin-badge"),
        pluginBadgeDone: read("plugin-badge-done"),
        pluginChip: read("plugin-chip"),
        pluginChipDone: read("plugin-chip-done"),
      };
    });

    expect(geometry.pluginChip).toEqual(geometry.hostChip);
    expect(geometry.pluginBadge).toEqual(geometry.hostBadge);
    expect(geometry.pluginBadgeDone).toEqual(geometry.hostBadgeDone);
    expect(geometry.pluginChipDone).toEqual(geometry.hostChipDone);
  }, 60_000);
});
