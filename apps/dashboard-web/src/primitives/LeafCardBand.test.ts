// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { LeafCard, type LeafCardTone } from "@/primitives/LeafCard";
import { useStyledPage } from "@/styles/testUtils";

// Settings model rows share a flat list surface. Selection changes the visible
// panel fill without shifting content or adding an ornamental edge.

const TONES: readonly LeafCardTone[] = ["active", "danger", "done", "neutral", "wait"];
const SELECTION_STATES = [false, true] as const;

function leafCaseMarkup(tone: LeafCardTone, selected: boolean): string {
  const leaf = renderToStaticMarkup(
    createElement(LeafCard, {
      as: "div",
      className: "settings-list-item settings-model-list-item",
      selected,
      tone,
      children: createElement(
        "div",
        { className: "settings-model-list-item-main perdura-leaf-card__title" },
        createElement("strong", null, "gpt-5-codex"),
      ),
    }),
  );
  return `<div data-case="${tone}/${selected ? "selected" : "unselected"}">${leaf}</div>`;
}

const FIXTURE = TONES.flatMap((tone) => SELECTION_STATES.map((selected) => leafCaseMarkup(tone, selected))).join(
  "",
);

const HARNESS = `
  * { box-sizing: border-box; }
  html, body { margin: 0; }
  .band-harness { display: grid; gap: 8px; width: 420px; padding: 20px; }
`;

// One inset shadow whose horizontal offset or spread reaches into the card's
// left edge. A shadow list is comma-separated; only inset entries with a
// positive first length paint a left band.
function insetLeftBandWidth(boxShadow: string): number {
  if (boxShadow === "none") {
    return 0;
  }
  const widths = boxShadow
    .split(/,(?![^(]*\))/u)
    .filter((entry) => entry.includes("inset"))
    .map((entry) => {
      const lengths = [...entry.matchAll(/(-?\d+(?:\.\d+)?)px/gu)].map((match) =>
        Number.parseFloat(match[1]),
      );
      // offset-x is the first length; a positive one pushes the shadow right,
      // painting a band down the left edge.
      return lengths[0] !== undefined && lengths[0] > 0 ? lengths[0] : 0;
    });
  return Math.max(0, ...widths);
}

interface BandCase {
  readonly case: string;
  readonly shadowBand: number;
  readonly stripeBand: number;
  readonly panelColor: string;
}

describe("leaf card left edge", () => {
  const renderPage = useStyledPage();

  async function measureBands(): Promise<readonly BandCase[]> {
    const page = await renderPage({
      harnessStyles: HARNESS,
      markup: `<div class="band-harness">${FIXTURE}</div>`,
      viewport: { height: 900, width: 1440 },
    });

    const rows = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>("[data-case]")].map((card) => {
        const panel = card.querySelector<HTMLElement>(".perdura-leaf-card__panel");
        const stripe = card.querySelector<HTMLElement>(".perdura-leaf-card__stripe");
        if (panel === null || stripe === null) {
          throw new Error(`Case ${card.dataset.case ?? "?"} is missing its frame.`);
        }
        const panelStyle = getComputedStyle(panel);
        return {
          case: card.dataset.case ?? "?",
          panelShadow: panelStyle.boxShadow,
          stripeBand: Number.parseFloat(panelStyle.marginLeft),
          panelColor: panelStyle.backgroundColor,
        };
      }),
    );

    return rows.map((row) => ({
      case: row.case,
      shadowBand: insetLeftBandWidth(row.panelShadow),
      stripeBand: row.stripeBand,
      panelColor: row.panelColor,
    }));
  }

  it("keeps every tone and selection state flat without an ornamental band", async () => {
    const bands = await measureBands();
    for (const band of bands) {
      expect(band.stripeBand, band.case).toBe(0);
      expect(band.shadowBand, band.case).toBe(0);
    }
  });

  it("indicates selection with one consistent visible fill across every tone", async () => {
    const bands = await measureBands();
    const selected = bands.filter((band) => band.case.endsWith("/selected"));
    const unselected = bands.filter((band) => band.case.endsWith("/unselected"));
    expect(selected).toHaveLength(TONES.length);
    expect(unselected).toHaveLength(TONES.length);
    expect(new Set(selected.map((band) => band.panelColor)).size).toBe(1);
    expect(new Set(unselected.map((band) => band.panelColor)).size).toBe(1);
    expect(selected[0]!.panelColor).not.toBe(unselected[0]!.panelColor);
  });

  it("keeps the flat panel inside its clipped frame during interaction", async () => {
    const page = await renderPage({
      harnessStyles: HARNESS,
      markup: `<div class="band-harness">${FIXTURE}</div>`,
      viewport: { height: 900, width: 1440 },
    });

    for (const interaction of ["hover", "focus"] as const) {
      const card = page.locator('[data-case="neutral/selected"]');
      if (interaction === "hover") {
        await card.hover();
      }
      if (interaction === "focus") {
        await card.focus();
      }
      const geometry = await card.evaluate((element) => {
        const frame = element.querySelector<HTMLElement>(".perdura-leaf-card__frame");
        const panel = element.querySelector<HTMLElement>(".perdura-leaf-card__panel");
        if (frame === null || panel === null) {
          throw new Error("Interactive LeafCard fixture is incomplete");
        }
        const frameRect = frame.getBoundingClientRect();
        const panelRect = panel.getBoundingClientRect();
        return {
          frameLeft: frameRect.left,
          frameRight: frameRect.right,
          panelLeft: panelRect.left,
          panelRight: panelRect.right,
          panelBorderRight: getComputedStyle(panel).borderRightWidth,
        };
      });

      expect(geometry.panelBorderRight).toBe("0px");
      expect(geometry.panelLeft).toBeGreaterThanOrEqual(geometry.frameLeft);
      expect(geometry.panelRight).toBeLessThanOrEqual(geometry.frameRight);
    }
  });
});
