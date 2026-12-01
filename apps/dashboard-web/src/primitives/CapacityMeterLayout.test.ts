// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { CapacityMeter, CapacityMeterTone } from "@/primitives/CapacityMeter";
import { useStyledPage } from "@/styles/testUtils";

/**
 * The capacity rail, exactly as `CapacityMeter` emits it (`renderToStaticMarkup`,
 * not a hand-typed `class="capacity-meter"` string): a fixture built from a
 * literal copy silently stops matching the moment the component's own
 * `fillPercent` clamp or className composition changes, and the assertions
 * below would then be exercising markup the component no longer produces.
 *
 * What a meter claims is a proportion, and a proportion is geometry: text
 * cannot tell a fill that reproduces its fraction from one that does not, and
 * a track that clips can hide an overflowing fill entirely.
 */
const CASES: ReadonlyArray<{ name: string; fraction: number; tone: CapacityMeterTone }> = [
  { fraction: 0, name: "empty", tone: CapacityMeterTone.Neutral },
  { fraction: 0.25, name: "quarter", tone: CapacityMeterTone.Ok },
  { fraction: 0.8, name: "most", tone: CapacityMeterTone.Warn },
  { fraction: 1, name: "full", tone: CapacityMeterTone.Danger },
];

function meterMarkup(): string {
  return CASES.map(
    ({ name, fraction, tone }) =>
      `<div data-case="${name}">${renderToStaticMarkup(createElement(CapacityMeter, { fraction, tone }))}</div>`,
  ).join("");
}

const MARKUP = `<div class="fixture">${meterMarkup()}</div>`;

const HARNESS_STYLES = `
  * { box-sizing: border-box; }
  body { margin: 0; }
  .fixture { inline-size: 400px; display: grid; gap: 8px; }
`;

const VIEWPORT = { height: 400, width: 600 } as const;

describe("Capacity meter", () => {
  const renderStyledPage = useStyledPage();

  it("fills exactly the share of the track its fraction states", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: MARKUP,
      viewport: VIEWPORT,
    });

    const measured = await page.$$eval("[data-case]", (wrappers) =>
      wrappers.map((wrapper) => {
        const track = wrapper.querySelector(".capacity-meter");
        const fill = wrapper.querySelector(".capacity-meter-fill");
        if (track === null || fill === null) {
          throw new Error("a capacity meter is missing its track or fill");
        }
        return {
          name: wrapper.getAttribute("data-case"),
          fillWidth: fill.getBoundingClientRect().width,
          trackWidth: track.getBoundingClientRect().width,
        };
      }),
    );
    expect(measured).toHaveLength(CASES.length);
    for (const [index, entry] of measured.entries()) {
      const expected = CASES[index]!.fraction * entry.trackWidth;
      expect(Math.abs(entry.fillWidth - expected)).toBeLessThan(1);
    }
    // A fraction of nothing draws nothing. The clause beside the meter is what
    // says whether that is a measured zero or a capacity nothing bounds.
    expect(measured[0]?.fillWidth).toBe(0);
  });

  it("clips a fill that would overrun the capacity it is drawn against", async () => {
    // `fraction: 1.8` exercises the component's own clamp (`fillPercent`)
    // rather than a hand-typed `style="width:180%"` that never touched it —
    // the prior fixture asserted only the CSS-side guard and never proved the
    // component clamps before it renders at all.
    const overrunMeter = renderToStaticMarkup(
      createElement(CapacityMeter, { fraction: 1.8, tone: CapacityMeterTone.Danger }),
    );
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: `<div class="fixture">${overrunMeter}</div>`,
      viewport: VIEWPORT,
    });

    // The component clamps before it renders; the track clipping is the second
    // guard, so a fill can never draw outside the capacity it measures.
    const overflow = await page.$eval(".capacity-meter", (node) => ({
      trackWidth: node.getBoundingClientRect().width,
      fillRight: node.querySelector(".capacity-meter-fill")!.getBoundingClientRect().right,
      trackRight: node.getBoundingClientRect().right,
      clipped: getComputedStyle(node).overflow,
    }));
    expect(overflow.clipped).toBe("hidden");
    expect(overflow.trackWidth).toBeGreaterThan(0);
    expect(overflow.fillRight).toBeGreaterThan(overflow.trackRight - 1);
  });
});
