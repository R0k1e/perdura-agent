// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { FlowStepRow } from "@/domains/chat/FlowStepRow";
import { formatSpan } from "@/primitives/span";
import type { ChannelFlowStepDetailRow } from "@/domains/chat/flowRow";
import { useStyledPage } from "@/styles/testUtils";

// A Step row with both a headline and a head-call, plus recorded changes and a
// measured duration — the fullest shape a row renders, and the one the "not
// compact enough" complaint was about. Headline and head-call used to each
// take their own stacked line inside `.ft` (flex-direction: column stacks
// every direct child); they now share one line via `.fline`, so the row is
// two content lines total — the same two the right column (`.fr`) already
// states (sent time, duration) — not three.
const ROW: ChannelFlowStepDetailRow = { changes: [
    { changeClass: "variables", count: 2 },
    { changeClass: "handles", count: 1 },
  ],
executionMs: 2400,
folded: false,
headCallLabel: "aggregate_error_logs(range=7d)",
id: "step-1",
intentSummary: "Aggregate last week's error logs into one table, grouped by endpoint",
kind: "step",
namespaceChangesRecorded: true,
sentAt: 0,
sentAtLabel: "14:02",
status: "completed",
stepIdx: 0,
step: { context_id: "job-1", run_id: "task-1", step_id: "task-1:0" } };

const FIXTURE = renderToStaticMarkup(
  createElement("div", { className: "flow-step-cluster" }, createElement(FlowStepRow, { row: ROW })),
);

describe("FlowStepRow", () => {
  const renderPage = useStyledPage();

  it("keeps the headline and head-call on one line, and the row to two content lines", async () => {
    const page = await renderPage({
      harnessStyles: ".fs { inline-size: 420px; }",
      markup: FIXTURE,
      viewport: { height: 400, width: 800 },
    });
    const geometry = await page.evaluate(() => {
      const required = (selector: string): HTMLElement => {
        const element = document.querySelector<HTMLElement>(selector);
        if (element === null) {
          throw new Error(`FlowStepRow fixture is missing ${selector}`);
        }
        return element;
      };
      const fline = required(".fline");
      const fint = required(".fint");
      const fcall = required(".fcall");
      const dl = required(".dl");
      const fintRect = fint.getBoundingClientRect();
      const fcallRect = fcall.getBoundingClientRect();
      return {
        dlTop: dl.getBoundingClientRect().top,
        flineBottom: fline.getBoundingClientRect().bottom,
        flineTop: fline.getBoundingClientRect().top,
        // Two differently-sized inline children (`.fint`'s prose size,
        // `.fcall`'s smaller mono size) centred in one flex row have
        // different heights, so their top edges are not expected to match —
        // what proves they share a line is that their vertical ranges
        // overlap, which stacked rows never do.
        fcallBottom: fcallRect.bottom,
        fcallTop: fcallRect.top,
        fintBottom: fintRect.bottom,
        fintTop: fintRect.top,
      };
    });
    // Same line: the headline and head-call's vertical ranges overlap.
    expect(geometry.fcallTop).toBeLessThan(geometry.fintBottom);
    expect(geometry.fintTop).toBeLessThan(geometry.fcallBottom);
    // One line's height, not two stacked: the merged row is no taller than
    // its own children.
    expect(geometry.flineBottom - geometry.flineTop).toBeLessThanOrEqual(
      Math.max(geometry.fintBottom - geometry.fintTop, geometry.fcallBottom - geometry.fcallTop) + 1,
    );
    // Two rows total: the delta-chip row starts where the merged line ends.
    expect(geometry.dlTop).toBeGreaterThanOrEqual(geometry.flineBottom);
  });

  it("keeps a multi-line intent summary on the headline's one line", async () => {
    const multiLine = renderToStaticMarkup(
      createElement(
        "div",
        { className: "flow-step-cluster" },
        createElement(FlowStepRow, {
          row: { ...ROW, intentSummary: "Observe the input.\nIt has two fields.\nReturn them now." },
        }),
      ),
    );
    const page = await renderPage({
      harnessStyles: ".fs { inline-size: 420px; }",
      markup: multiLine,
      viewport: { height: 400, width: 800 },
    });
    const geometry = await page.evaluate(() => {
      const fint = document.querySelector<HTMLElement>(".fint");
      const fcall = document.querySelector<HTMLElement>(".fcall");
      if (fint === null || fcall === null) {
        throw new Error("FlowStepRow fixture is missing .fint or .fcall");
      }
      const lineHeight = Number.parseFloat(getComputedStyle(fint).lineHeight);
      const fintRect = fint.getBoundingClientRect();
      const fcallRect = fcall.getBoundingClientRect();
      return {
        fcallBottom: fcallRect.bottom,
        fcallTop: fcallRect.top,
        fintBottom: fintRect.bottom,
        fintHeight: fintRect.height,
        fintTop: fintRect.top,
        lineHeight,
      };
    });
    // One line tall, however many line breaks the summary carries.
    expect(geometry.fintHeight).toBeLessThan(geometry.lineHeight * 1.5);
    // Still sharing the headline line with the head call.
    expect(geometry.fcallTop).toBeLessThan(geometry.fintBottom);
    expect(geometry.fintTop).toBeLessThan(geometry.fcallBottom);
  });

  it("keeps the right column's duration on its own second row, always visible", async () => {
    const page = await renderPage({
      harnessStyles: ".fs { inline-size: 420px; }",
      markup: FIXTURE,
      viewport: { height: 400, width: 800 },
    });
    const geometry = await page.evaluate(() => {
      const frt = [...document.querySelectorAll<HTMLElement>(".fr .frt")];
      if (frt.length !== 2) {
        throw new Error(`Expected sent time and duration, found ${frt.length} .frt nodes`);
      }
      return {
        durationText: frt[1].textContent,
        durationVisible: getComputedStyle(frt[1]).display !== "none"
          && getComputedStyle(frt[1]).visibility !== "hidden",
        timeTop: frt[0].getBoundingClientRect().top,
        durationTop: frt[1].getBoundingClientRect().top,
      };
    });
    expect(geometry.durationVisible).toBe(true);
    expect(geometry.durationText).toBe(formatSpan(2.4));
    expect(geometry.durationTop).toBeGreaterThan(geometry.timeTop);
  });
});
