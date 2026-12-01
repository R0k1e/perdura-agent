// @vitest-environment node

import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";
import { Inline } from "@/primitives/StyleUtilities";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "@/styles/testUtils";

// Production markup, class for class, of DisclosureTree's row shape
// (DisclosureTree.tsx): `[leading][marker][label][trailing]`, where the
// marker cell only renders at all when the row was given one — a row with
// no marker omits the `<span class="tree-node-marker">` entirely rather than
// rendering it empty, so it reserves no width. Every real sibling list
// either always passes a marker or never does, so within one list this still
// starts every label at the same offset; the two rows below stand in for
// two rows of such a list (both markerless, matching e.g. active job rows).
const TREE_FIXTURE = `
  <ul class="tree-root">
    <li class="tree-node" style="--tree-depth:1">
      <div class="tree-node-row-shell">
        <button class="tree-node-row" type="button">
          <span class="tree-node-leading">&#9656;</span>
          ${renderToStaticMarkup(createElement(Inline<"span">, { align: "center", gap: "tight", as: "span", className: "tree-node-body", dangerouslySetInnerHTML: { __html: `
            <span class="tree-node-label">运行中</span>
            <span class="tree-node-trailing">1</span>
          ` } }))}
        </button>
      </div>
    </li>
    <li class="tree-node tree-node--leaf" style="--tree-depth:1">
      <div class="tree-node-row-shell">
        <button class="tree-node-row" type="button">
          <span class="tree-node-leading"></span>
          ${renderToStaticMarkup(createElement(Inline<"span">, { align: "center", gap: "tight", as: "span", className: "tree-node-body", dangerouslySetInnerHTML: { __html: `
            <span class="tree-node-label">Job assistant</span>
          ` } }))}
        </button>
      </div>
    </li>
  </ul>
`;

// Two rows whose marker/leading glyphs have deliberately different intrinsic
// widths, standing in for e.g. a narrow disclosure caret next to a wider
// archive icon, or one scope-state icon next to another. Product feedback:
// centering each glyph inside its fixed-size cell (`place-items: center`)
// gives every row's icon its own centered-but-different offset, which reads
// as an uneven column; starting each glyph at the cell's own left edge
// (`justify-items: start`) gives every row's icon the same shared left edge,
// matching `.tree-node-label`'s already left-flowing text.
const VARYING_ICON_WIDTH_TREE_FIXTURE = `
  <ul class="tree-root">
    <li class="tree-node" style="--tree-depth:1">
      <div class="tree-node-row-shell">
        <button class="tree-node-row" type="button">
          <span class="tree-node-leading">
            <span class="fixture-glyph" style="display:inline-block;width:6px;height:6px;background:currentColor;"></span>
          </span>
          ${renderToStaticMarkup(createElement(Inline<"span">, { align: "center", gap: "tight", as: "span", className: "tree-node-body", dangerouslySetInnerHTML: { __html: `
            <span class="tree-node-marker">
              <span class="fixture-glyph" style="display:inline-block;width:6px;height:6px;background:currentColor;"></span>
            </span>
            <span class="tree-node-label">Narrow icon row</span>
          ` } }))}
        </button>
      </div>
    </li>
    <li class="tree-node" style="--tree-depth:1">
      <div class="tree-node-row-shell">
        <button class="tree-node-row" type="button">
          <span class="tree-node-leading">
            <span class="fixture-glyph" style="display:inline-block;width:14px;height:14px;background:currentColor;"></span>
          </span>
          ${renderToStaticMarkup(createElement(Inline<"span">, { align: "center", gap: "tight", as: "span", className: "tree-node-body", dangerouslySetInnerHTML: { __html: `
            <span class="tree-node-marker">
              <span class="fixture-glyph" style="display:inline-block;width:14px;height:14px;background:currentColor;"></span>
            </span>
            <span class="tree-node-label">Wide icon row</span>
          ` } }))}
        </button>
      </div>
    </li>
  </ul>
`;

describe("tree row marker-cell alignment", () => {
  const renderPage = useStyledPage();

  it("starts every row's label at the same offset when neither sibling carries a marker", async () => {
    const page = await renderPage({
      harnessStyles: "* { box-sizing: border-box; } html, body { margin: 0; }",
      markup: TREE_FIXTURE,
      viewport: { height: 200, width: 400 },
    });
    const offsets = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>(".tree-node-label")].map(
        (label) => label.getBoundingClientRect().left,
      ),
    );

    expect(offsets).toHaveLength(2);
    expect(offsets[0]).toBeCloseTo(offsets[1], 0);
  });
});

describe("tree leading/marker icon alignment", () => {
  const renderPage = useStyledPage();

  it("starts each row's leading-cell icon at the cell's own left edge regardless of the icon's rendered width", async () => {
    const page = await renderPage({
      harnessStyles: "* { box-sizing: border-box; } html, body { margin: 0; }",
      markup: VARYING_ICON_WIDTH_TREE_FIXTURE,
      viewport: { height: 200, width: 400 },
    });
    const offsets = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>(".tree-node-leading")].map((cell) => {
        const glyph = cell.querySelector<HTMLElement>(".fixture-glyph");
        if (glyph === null) {
          throw new Error("Fixture is missing .fixture-glyph inside .tree-node-leading");
        }
        return glyph.getBoundingClientRect().left - cell.getBoundingClientRect().left;
      }),
    );

    expect(offsets).toHaveLength(2);
    // A centered narrow glyph and a centered wide glyph sit at different
    // offsets from the cell's left edge; a start-aligned glyph sits at the
    // same (near-zero) offset regardless of its own width.
    expect(offsets[0]).toBeCloseTo(0, 0);
    expect(offsets[1]).toBeCloseTo(0, 0);
    expect(offsets[0]).toBeCloseTo(offsets[1], 0);
  });

  it("starts each row's marker-cell icon at the cell's own left edge regardless of the icon's rendered width", async () => {
    const page = await renderPage({
      harnessStyles: "* { box-sizing: border-box; } html, body { margin: 0; }",
      markup: VARYING_ICON_WIDTH_TREE_FIXTURE,
      viewport: { height: 200, width: 400 },
    });
    const offsets = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>(".tree-node-marker")].map((cell) => {
        const glyph = cell.querySelector<HTMLElement>(".fixture-glyph");
        if (glyph === null) {
          throw new Error("Fixture is missing .fixture-glyph inside .tree-node-marker");
        }
        return glyph.getBoundingClientRect().left - cell.getBoundingClientRect().left;
      }),
    );

    expect(offsets).toHaveLength(2);
    expect(offsets[0]).toBeCloseTo(0, 0);
    expect(offsets[1]).toBeCloseTo(0, 0);
    expect(offsets[0]).toBeCloseTo(offsets[1], 0);
  });
});
