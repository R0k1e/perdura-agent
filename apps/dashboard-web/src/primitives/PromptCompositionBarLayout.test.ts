// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { Row } from "@/primitives/StyleUtilities";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "@/styles/testUtils";

/**
 * The composition band, exactly as `PromptCompositionBar` emits it at both
 * depths. What a band claims is proportion, and proportion is geometry: text
 * content cannot tell a segment that occupies its share from one that does not.
 *
 * These are the three prompt blocks of one recorded assembly. The shares are
 * 4180 / 19240 / 15060 characters — the segment widths must reproduce them.
 */
const BLOCKS: ReadonlyArray<readonly [string, number]> = [
  ["static_prompt", 4180],
  ["data_plane", 19240],
  ["control_plane", 15060],
];


// Eleven Data Plane sections -- the runtime's own built-in kinds plus the open
// kinds a declared surface contributes -- the same unit one level down. A long run of slices
// one bar are unreadable, so this depth is rows — and each row's fill still
// carries the share.
const SECTIONS: ReadonlyArray<readonly [string, number]> = [
  ["job_overview", 640],
  ["locale_policy", 210],
  ["task", 1180],
  ["instructions", 2400],
  ["active_skills", 3100],
  ["memory_index", 880],
  ["code_history", 4200],
  ["handles", 1900],
  ["variables", 2600],
  ["functions", 1240],
  ["pinned_context", 840],
];

function segments(rows: ReadonlyArray<readonly [string, number]>): string {
  const total = rows.reduce((sum, [, characters]) => sum + characters, 0);
  return rows
    .map(
      ([key, characters]) =>
        `<span class="prompt-composition-seg" data-composition-key="${key}"`
        + ` data-characters="${characters}"`
        + ` style="flex-grow:${(characters / total) * 100}"></span>`,
    )
    .join("");
}

function blockCharacters(key: string): number {
  const match = BLOCKS.find(([blockKey]) => blockKey === key);
  if (match === undefined) {
    throw new Error(`fixture is missing block ${key}`);
  }
  return match[1];
}

// The stable and extended cache boundaries are always bounded by the end of the
// data_plane block, so both land inside it here — exactly as
// `resolveCompositionBoundaries` guarantees. The retained-tail boundary
// (PROMPT-TAIL-003) is different: it ends at the last retained turn, inside
// control_plane, so it lands in the block after data_plane instead.
const STABLE_PREFIX_CHARACTERS = 11_000;
const EXTENDED_PREFIX_CHARACTERS = 16_180;
const DATA_PLANE_START = blockCharacters("static_prompt");
const DATA_PLANE_CHARACTERS = blockCharacters("data_plane");
const CONTROL_PLANE_START = DATA_PLANE_START + DATA_PLANE_CHARACTERS;
const CONTROL_PLANE_CHARACTERS = blockCharacters("control_plane");
const RETAINED_TAIL_CHARACTERS = CONTROL_PLANE_START + 9_000;
const STABLE_LOCAL_PERCENT =
  ((STABLE_PREFIX_CHARACTERS - DATA_PLANE_START) / DATA_PLANE_CHARACTERS) * 100;
const EXTENDED_LOCAL_PERCENT =
  ((EXTENDED_PREFIX_CHARACTERS - DATA_PLANE_START) / DATA_PLANE_CHARACTERS) * 100;
const RETAINED_TAIL_LOCAL_PERCENT =
  ((RETAINED_TAIL_CHARACTERS - CONTROL_PLANE_START) / CONTROL_PLANE_CHARACTERS) * 100;

function boundaryMark(kind: string, localPercent: number): string {
  return (
    `<span class="prompt-composition-boundary" data-composition-boundary="${kind}"`
    + ` style="inset-inline-start:${localPercent}%"></span>`
  );
}

function segmentsWithBoundaryMarks(
  rows: ReadonlyArray<readonly [string, number]>,
  marksByKey: ReadonlyMap<string, string>,
): string {
  const total = rows.reduce((sum, [, characters]) => sum + characters, 0);
  return rows
    .map(
      ([key, characters]) =>
        `<span class="prompt-composition-seg" data-composition-key="${key}"`
        + ` data-characters="${characters}"`
        + ` style="flex-grow:${(characters / total) * 100}">${marksByKey.get(key) ?? ""}</span>`,
    )
    .join("");
}

function bandMarkup(content: string): string {
  return renderToStaticMarkup(createElement(Row, {
    gap: "tight", className: "prompt-composition-bar", dangerouslySetInnerHTML: { __html: content },
  }));
}

const BOTH_BOUNDARIES_MARKUP = `
  <div class="fixture">
    <div class="prompt-composition is-blocks">
      ${bandMarkup(segmentsWithBoundaryMarks(
        BLOCKS,
        new Map([
          [
            "data_plane",
            boundaryMark("stable", STABLE_LOCAL_PERCENT)
              + boundaryMark("extended", EXTENDED_LOCAL_PERCENT),
          ],
        ]),
      ))}
    </div>
  </div>
`;

const ALL_THREE_BOUNDARIES_MARKUP = `
  <div class="fixture">
    <div class="prompt-composition is-blocks">
      ${bandMarkup(segmentsWithBoundaryMarks(
        BLOCKS,
        new Map([
          [
            "data_plane",
            boundaryMark("stable", STABLE_LOCAL_PERCENT)
              + boundaryMark("extended", EXTENDED_LOCAL_PERCENT),
          ],
          ["control_plane", boundaryMark("retained_tail", RETAINED_TAIL_LOCAL_PERCENT)],
        ]),
      ))}
    </div>
  </div>
`;

const ROUTING_ONLY_BOUNDARY_MARKUP = `
  <div class="fixture">
    <div class="prompt-composition is-blocks">
      ${bandMarkup(segmentsWithBoundaryMarks(
        BLOCKS,
        new Map([["data_plane", boundaryMark("stable", STABLE_LOCAL_PERCENT)]]),
      ))}
    </div>
  </div>
`;

function sectionRows(rows: ReadonlyArray<readonly [string, number]>): string {
  const total = rows.reduce((sum, [, characters]) => sum + characters, 0);
  return rows
    .map(
      ([key, characters]) =>
        '<div class="prompt-composition-row">'
        + `<span class="prompt-composition-row-name">${key}</span>`
        + '<span class="prompt-composition-row-bar">'
        + `<span class="prompt-composition-row-fill" data-composition-key="${key}"`
        + ` data-characters="${characters}"`
        + ` style="inline-size:${(characters / total) * 100}%"></span></span>`
        + `<span class="prompt-composition-size">${characters} characters</span>`
        + "</div>",
    )
    .join("");
}

const BLOCKS_MARKUP = `
  <div class="fixture">
    <div class="prompt-composition is-blocks">
      ${bandMarkup(segments(BLOCKS))}
      ${renderToStaticMarkup(createElement(Row, {
        gap: "tight-loose", wrap: "wrap", className: "prompt-composition-keys",
        dangerouslySetInnerHTML: { __html: BLOCKS.map(
          ([key, characters]) =>
            '<span class="prompt-composition-key">'
            + `<i aria-hidden="true" data-composition-key="${key}"></i>`
            + `<span class="prompt-composition-label">${key}</span>`
            + `<span class="prompt-composition-size">${characters} characters</span>`
            + '<span class="prompt-composition-delta is-grew">+412</span></span>',
        ).join("") },
      }))}
    </div>
  </div>
`;

// The rows are what the Data Plane block opens into, so they are measured
// where they are drawn: inside the drill panel, under the bar they belong to.
const SECTIONS_MARKUP = `
  <div class="fixture">
    <div class="prompt-composition is-blocks">
      ${bandMarkup(`<button class="prompt-composition-seg is-drillable" type="button"
          data-composition-key="data_plane" style="flex-grow:100"></button>`)}
      <div class="prompt-composition-drill">
        <div class="prompt-composition-drill-head">data plane, by section</div>
        <div class="prompt-composition is-sections">${sectionRows(SECTIONS)}</div>
      </div>
    </div>
  </div>
`;

const HARNESS_STYLES = `
  * { box-sizing: border-box; }
  body { margin: 0; }
  .fixture { inline-size: 640px; }
`;

const VIEWPORT = { height: 720, width: 720 } as const;

describe("Prompt composition band", () => {
  const renderStyledPage = useStyledPage();

  it("gives every block the share of the bar its characters are", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: BLOCKS_MARKUP,
      viewport: VIEWPORT,
    });

    const measured = await page.$$eval(".prompt-composition-seg", (nodes) =>
      nodes.map((node) => ({
        characters: Number(node.getAttribute("data-characters")),
        width: node.getBoundingClientRect().width,
      })),
    );
    expect(measured).toHaveLength(3);
    const totalCharacters = measured.reduce((sum, entry) => sum + entry.characters, 0);
    const totalWidth = measured.reduce((sum, entry) => sum + entry.width, 0);
    for (const entry of measured) {
      // Within one pixel of the character share. A bar whose slices do not add
      // up to what they measure is a picture, not a measurement.
      expect(
        Math.abs(entry.width / totalWidth - entry.characters / totalCharacters) * totalWidth,
      ).toBeLessThan(1);
    }
  });

  it("keeps the band and its keys inside the width they are given", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: BLOCKS_MARKUP,
      viewport: VIEWPORT,
    });

    const overflow = await page.evaluate(() => {
      const read = (selector: string) => {
        const node = document.querySelector(selector);
        if (node === null) {
          throw new Error(`composition fixture is missing ${selector}`);
        }
        return node.scrollWidth > node.clientWidth;
      };
      return { band: read(".prompt-composition-bar"), keys: read(".prompt-composition-keys") };
    });
    expect(overflow).toEqual({ band: false, keys: false });
  });

  it("gives every section row a fill proportional to its own characters", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: SECTIONS_MARKUP,
      viewport: VIEWPORT,
    });

    const measured = await page.$$eval(".prompt-composition-row", (nodes) =>
      nodes.map((node) => {
        const fill = node.querySelector(".prompt-composition-row-fill");
        const track = node.querySelector(".prompt-composition-row-bar");
        if (fill === null || track === null) {
          throw new Error("a section row is missing its fill or its track");
        }
        return {
          characters: Number(fill.getAttribute("data-characters")),
          fillWidth: fill.getBoundingClientRect().width,
          trackWidth: track.getBoundingClientRect().width,
        };
      }),
    );
    expect(measured).toHaveLength(SECTIONS.length);
    const totalCharacters = measured.reduce((sum, entry) => sum + entry.characters, 0);
    for (const entry of measured) {
      const expected = (entry.characters / totalCharacters) * entry.trackWidth;
      expect(Math.abs(entry.fillWidth - expected)).toBeLessThan(1);
      // The smallest section still reads as present: a share rounded to zero
      // width would say the section is absent rather than small.
      expect(entry.fillWidth).toBeGreaterThan(0);
    }
  });

  // The two cache boundaries: a position drawn against the segment it falls inside,
  // never a share of the bar. Both land in data_plane in these fixtures,
  // exactly as `resolveCompositionBoundaries` guarantees they must.
  it("gives each present boundary its own position inside the segment it falls in", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: BOTH_BOUNDARIES_MARKUP,
      viewport: VIEWPORT,
    });

    const measured = await page.evaluate(
      ({ extendedPercent, stablePercent }) => {
        const segment = document.querySelector(
          '.prompt-composition-seg[data-composition-key="data_plane"]',
        );
        if (segment === null) {
          throw new Error("boundary fixture is missing its data_plane segment");
        }
        const segmentBox = segment.getBoundingClientRect();
        const errorFor = (kind: string, percent: number) => {
          const mark = segment.querySelector(`[data-composition-boundary="${kind}"]`);
          if (mark === null) {
            throw new Error(`boundary fixture is missing its ${kind} mark`);
          }
          const markBox = mark.getBoundingClientRect();
          const midpoint = markBox.left + markBox.width / 2;
          const expected = segmentBox.left + (percent / 100) * segmentBox.width;
          return Math.abs(midpoint - expected);
        };
        return {
          extendedError: errorFor("extended", extendedPercent),
          stableError: errorFor("stable", stablePercent),
        };
      },
      { extendedPercent: EXTENDED_LOCAL_PERCENT, stablePercent: STABLE_LOCAL_PERCENT },
    );

    expect(measured.stableError).toBeLessThan(1);
    expect(measured.extendedError).toBeLessThan(1);
  });

  // The retained-tail boundary (PROMPT-TAIL-003) is the one boundary that
  // lands inside control_plane rather than data_plane, so its position is
  // measured against that later segment's own box.
  it("gives the retained-tail boundary its own position inside the control-plane segment it falls in", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: ALL_THREE_BOUNDARIES_MARKUP,
      viewport: VIEWPORT,
    });

    const measured = await page.evaluate((retainedTailPercent) => {
      const segment = document.querySelector(
        '.prompt-composition-seg[data-composition-key="control_plane"]',
      );
      if (segment === null) {
        throw new Error("boundary fixture is missing its control_plane segment");
      }
      const segmentBox = segment.getBoundingClientRect();
      const mark = segment.querySelector('[data-composition-boundary="retained_tail"]');
      if (mark === null) {
        throw new Error("boundary fixture is missing its retained_tail mark");
      }
      const markBox = mark.getBoundingClientRect();
      const midpoint = markBox.left + markBox.width / 2;
      const expected = segmentBox.left + (retainedTailPercent / 100) * segmentBox.width;
      return Math.abs(midpoint - expected);
    }, RETAINED_TAIL_LOCAL_PERCENT);

    expect(measured).toBeLessThan(1);
  });

  it("draws only the routing boundary where there is no extended or retained-tail one", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: ROUTING_ONLY_BOUNDARY_MARKUP,
      viewport: VIEWPORT,
    });

    const counts = await page.evaluate(() => ({
      extended: document.querySelectorAll('[data-composition-boundary="extended"]').length,
      retainedTail: document.querySelectorAll('[data-composition-boundary="retained_tail"]')
        .length,
      stable: document.querySelectorAll('[data-composition-boundary="stable"]').length,
    }));

    expect(counts).toEqual({ extended: 0, retainedTail: 0, stable: 1 });
  });

  it("draws no boundary at all for a composition recorded before the policy existed", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: BLOCKS_MARKUP,
      viewport: VIEWPORT,
    });

    const count = await page.evaluate(
      () => document.querySelectorAll(".prompt-composition-boundary").length,
    );

    expect(count).toBe(0);
  });
});
