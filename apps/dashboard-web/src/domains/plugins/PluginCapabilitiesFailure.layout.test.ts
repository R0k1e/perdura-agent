// @vitest-environment node
import { Cluster, Grid } from "@/primitives/StyleUtilities";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "@/styles/testUtils";
import { FailureNote } from "@/infra/platform/failurePresentation";

// The reported defect: `.plugin-capabilities-error p` (a bare descendant
// selector in `plugins.css`) matched every line `FailureNote` renders. At
// specificity (0,1,1) it outranked `.failure-note__statement` (0,1,0) in
// `primitives.css`, so the statement — the one line whose whole job is to read
// as a failure — was repainted `--muted`, and the origin and request lines were
// shrunk to note size. Reading the CSS source cannot catch a rule that fires
// and wins on specificity alone; only a rendered page's own computed style can.
//
// Asserted as a relation rather than against a colour literal: the same
// `FailureNote` is rendered inside the capabilities failure region and outside
// it, and the two statements must resolve to the same colour. A token change
// moves both, and only a rule reaching into the primitive moves one.
function failureNoteMarkup(): string {
  return renderToStaticMarkup(
    createElement(FailureNote, {
      context: "Could not load plugin detail.",
      failure: new Error("Gateway timed out reading the package"),
    }),
  );
}

// Production chain, class for class: `PluginCapabilitiesSection.tsx` renders
// the note and a retry button as the two children of
// `.plugin-capabilities-error`.
function capabilitiesFailureFixture(): string {
  return `
    ${renderToStaticMarkup(createElement(Grid<"section">, { columns: "implicit", gap: "normal", as: "section", className: "plugin-detail-section plugin-capabilities", dangerouslySetInnerHTML: { __html: `
      ${renderToStaticMarkup(createElement(Cluster, { wrap: "nowrap", justify: "space-between", className: "plugin-capabilities-error", dangerouslySetInnerHTML: { __html: `
        ${failureNoteMarkup()}
        <button class="btn btn--secondary" type="button">Retry</button>
      ` } }))}
    ` } }))}
    ${renderToStaticMarkup(createElement(Grid<"section">, { columns: "implicit", gap: "normal", as: "section", className: "plugin-detail-section", id: "unstyled-peer", dangerouslySetInnerHTML: { __html: `
      ${failureNoteMarkup()}
    ` } }))}
  `;
}

const WIDE_VIEWPORT = { height: 900, width: 1440 } as const;

describe("plugin capabilities failure typography", () => {
  const renderPage = useStyledPage();

  it("leaves the failure note's own lines to the failure note, inside the capabilities region", async () => {
    const page = await renderPage({
      markup: capabilitiesFailureFixture(),
      viewport: WIDE_VIEWPORT,
    });
    const measured = await page.evaluate(() => {
      const required = (selector: string): HTMLElement => {
        const element = document.querySelector<HTMLElement>(selector);
        if (element === null) {
          throw new Error(`Capabilities failure fixture is missing ${selector}`);
        }
        return element;
      };
      const inside = required(
        ".plugin-capabilities-error > .failure-note > .failure-note__statement",
      );
      const outside = required("#unstyled-peer > .failure-note > .failure-note__statement");
      const insideStyle = getComputedStyle(inside);
      const outsideStyle = getComputedStyle(outside);
      return {
        insideColor: insideStyle.color,
        outsideColor: outsideStyle.color,
        insideFontSize: insideStyle.fontSize,
        outsideFontSize: outsideStyle.fontSize,
      };
    });

    expect(measured.insideColor).toBe(measured.outsideColor);
    expect(measured.insideFontSize).toBe(measured.outsideFontSize);
  });
});
