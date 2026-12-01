// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { FailureDetails } from "@/infra/platform/failurePresentation";
import { useStyledPage } from "@/styles/testUtils";

// A provider's text and a request URL are the longest lines of a model failure's
// details; the URL is one unbroken token no space-based wrap can split.
const LONG_PROVIDER_LINE = `provider said: ${"unrecognised model name ".repeat(30)}`;
const LONG_URL_LINE = `request URL: http://127.0.0.1:8601/${"segment".repeat(40)}?payload=${"x".repeat(300)}`;
const EVIDENCE = ["category: model_not_found", "status: 404", LONG_PROVIDER_LINE, LONG_URL_LINE].join("\n");

describe("a failure's technical details", () => {
  const renderStyledPage = useStyledPage();

  it.each([390, 1280])("keep long lines inside their box at %i px", async (width) => {
    const page = await renderStyledPage({
      harnessStyles: "* { box-sizing: border-box; } body { margin: 0; } .fixture { inline-size: 100%; }",
      markup: `<div class="fixture">${renderToStaticMarkup(createElement(FailureDetails, { evidence: EVIDENCE }))}</div>`,
      viewport: { height: 800, width },
    });
    await page.evaluate(() => document.querySelector("details")?.setAttribute("open", ""));
    const measured = await page.evaluate(() => {
      const pre = document.querySelector<HTMLElement>(".failure-note__details .code-block-pre")!;
      const box = document.querySelector<HTMLElement>(".failure-note__details .code-block")!;
      return {
        boxOverflow: box.scrollWidth > box.clientWidth,
        pageOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
        preOverflow: pre.scrollWidth > pre.clientWidth,
        text: pre.textContent,
      };
    });
    expect(measured.preOverflow).toBe(false);
    expect(measured.boxOverflow).toBe(false);
    expect(measured.pageOverflow).toBe(false);
    expect(measured.text).toBe(EVIDENCE);
  });
});
