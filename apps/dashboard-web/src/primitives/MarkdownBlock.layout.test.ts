// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { CodeBlock } from "./CodeBlock";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "@/styles/testUtils";

// One unbroken "word" no wrap algorithm can break on a space, exactly the
// shape a URL or a long identifier takes in a Step's assembled Data Plane
// text (`StepAssembledSections` passes `className="data-plane-markdown"` to
// this `MarkdownBlock`, which lands on the outer `.markdown-block` wrapper).
const LONG_UNBROKEN_LINE = `https://example.test/${"segment".repeat(40)}?payload=${"x".repeat(300)}`;

const ASSEMBLED_TEXT_SOURCE_MARKUP = `
  <div class="fixture">
    <div class="markdown-block data-plane-markdown">
      <div class="code-block">
        <pre class="code-block-pre"><code>${LONG_UNBROKEN_LINE}</code></pre>
      </div>
    </div>
  </div>
`;

// The markup a Step's code renders: a bare `.code-block` with no
// `.markdown-block` ancestor. Its line numbers belong to logical lines, so this
// usage must keep scrolling rather than wrapping.
const STEP_CODE_MARKUP = renderToStaticMarkup(createElement("div", { className: "fixture" }, createElement("div", { className: "step-detail-code" }, createElement(CodeBlock, { code: LONG_UNBROKEN_LINE, lineNumbers: true }))));

const HARNESS_STYLES = `
  * { box-sizing: border-box; }
  body { margin: 0; }
  .fixture { inline-size: 640px; }
`;

const VIEWPORT = { height: 400, width: 720 } as const;

describe("assembled-text source view (data-plane-markdown) wraps long lines", () => {
  const renderStyledPage = useStyledPage();

  it("wraps rather than forcing horizontal scroll", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: ASSEMBLED_TEXT_SOURCE_MARKUP,
      viewport: VIEWPORT,
    });
    const measured = await page.evaluate(() => {
      const pre = document.querySelector<HTMLElement>(".data-plane-markdown .code-block-pre")!;
      return {
        horizontalOverflow: pre.scrollWidth > pre.clientWidth,
        whiteSpace: getComputedStyle(pre).whiteSpace,
      };
    });

    expect(measured.whiteSpace).toBe("pre-wrap");
    expect(measured.horizontalOverflow).toBe(false);
  });
});

describe("Step Detail's own code block keeps horizontal scroll", () => {
  const renderStyledPage = useStyledPage();

  it("does not wrap, so the source-line gutter stays one visual line per logical line", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: STEP_CODE_MARKUP,
      viewport: VIEWPORT,
    });
    const measured = await page.evaluate(() => {
      const pre = document.querySelector<HTMLElement>(".step-detail-code .code-block-pre")!;
      return {
        horizontalOverflow: pre.scrollWidth > pre.clientWidth,
        whiteSpace: getComputedStyle(pre).whiteSpace,
      };
    });

    expect(measured.whiteSpace).not.toBe("pre-wrap");
    expect(measured.horizontalOverflow).toBe(true);
  });
});
