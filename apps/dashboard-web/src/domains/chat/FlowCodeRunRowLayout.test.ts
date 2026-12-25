// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { FlowCodeRunRow } from "@/domains/chat/FlowCodeRunRow";
import type { ChannelFlowCodeRunDetailRow } from "@/domains/chat/flowRow";
import { formatSpan } from "@/primitives/span";
import { useStyledPage } from "@/styles/testUtils";

const ROW: ChannelFlowCodeRunDetailRow = {
  changes: [
    { changeClass: "variables", count: 2 },
    { changeClass: "handles", count: 1 },
  ],
  codeRun: { context_id: "job-1", inference_id: "inf-1", code_run_id: "cr-1" },
  number: 1,
  executionMs: 2400,
  folded: false,
  headCallLabel: "aggregate_error_logs(range=7d)",
  id: "code_run:cr-1",
  kind: "code_run",
  namespaceChangesRecorded: true,
  origin: "inference",
  sentAt: 0,
  sentAtLabel: "14:02",
  status: "succeeded",
  title: "Aggregate last week's error logs into one table, grouped by endpoint",
  wakeKind: "code",
};

const FIXTURE = renderToStaticMarkup(
  createElement("div", { className: "flow-step-cluster-segment" }, createElement(FlowCodeRunRow, { row: ROW })),
);

describe("FlowCodeRunRow", () => {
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
          throw new Error(`FlowCodeRunRow fixture is missing ${selector}`);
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
        fcallBottom: fcallRect.bottom,
        fcallTop: fcallRect.top,
        fintBottom: fintRect.bottom,
        fintTop: fintRect.top,
      };
    });
    expect(geometry.fcallTop).toBeLessThan(geometry.fintBottom);
    expect(geometry.fintTop).toBeLessThan(geometry.fcallBottom);
    expect(geometry.flineBottom - geometry.flineTop).toBeLessThanOrEqual(
      Math.max(geometry.fintBottom - geometry.fintTop, geometry.fcallBottom - geometry.fcallTop) + 1,
    );
    expect(geometry.dlTop).toBeGreaterThanOrEqual(geometry.flineBottom);
  });

  it("keeps a multi-line title on the headline's one line", async () => {
    const multiLine = renderToStaticMarkup(
      createElement(
        "div",
        { className: "flow-step-cluster-segment" },
        createElement(FlowCodeRunRow, {
          row: { ...ROW, title: "Observe the input.\nIt has two fields.\nReturn them now." },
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
        throw new Error("FlowCodeRunRow fixture is missing .fint or .fcall");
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
    expect(geometry.fintHeight).toBeLessThan(geometry.lineHeight * 1.5);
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
        durationVisible:
          getComputedStyle(frt[1]).display !== "none"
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
