// @vitest-environment node

import { Grid, Row } from "@/primitives/StyleUtilities";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { describe, expect, it } from "vitest";
import { LayoutBadge } from "@/primitives/DashboardLayout";
import { LeafCard } from "@/primitives/LeafCard";
import { MarkdownBlock } from "@/primitives/MarkdownBlock";
import { SettingsRow } from "@/primitives/settingsDisplay";
import { useStyledPage } from "@/styles/testUtils";

describe("Dashboard coherence primitives", () => {
  const renderPage = useStyledPage();

  it("keeps approval badge text readable on its accent fill", async () => {
    const badge = renderToStaticMarkup(createElement(LayoutBadge, { tone: "solid", children: "Approval request" }));
    const page = await renderPage({
      markup: `<div class="chat-bubble--interaction">${renderToStaticMarkup(createElement(Row, { align: "center", gap: "normal", className: "agent-ask-kind-row", dangerouslySetInnerHTML: { __html: `${badge}` } }))}</div>`,
      viewport: { height: 320, width: 800 },
    });
    const colors = await page.locator(".badge--solid").evaluate((node) => {
      const style = getComputedStyle(node);
      return { background: style.backgroundColor, foreground: style.color };
    });
    expect(colors.foreground).not.toBe(colors.background);
    expect(colors.foreground).not.toBe("rgb(128, 128, 128)");
  });

  it("renders leaf cards without elevation", async () => {
    // Rendered via the real `LeafCard` (`renderToStaticMarkup`) rather than a
    // hand-typed `class="perdura-leaf-card"` markup fragment: the primitive also
    // composes `is-tone-<tone>` and the band/selection state classes onto the same
    // element, which a literal fixture silently drops the moment it drifts
    // from the component's actual composition.
    const leafMarkup = renderToStaticMarkup(createElement(LeafCard, { children: "Mount" }));
    const page = await renderPage({
      markup: leafMarkup,
      viewport: { height: 320, width: 800 },
    });
    expect(await page.locator(".perdura-leaf-card").evaluate((node) => getComputedStyle(node).boxShadow)).toBe("none");
  });

  it("keeps embedded Data Plane Markdown below its host pane title", async () => {
    // `className="data-plane-markdown"` is the exact wiring
    // `MemoryIndexRegion.tsx` uses for a memory bundle's rendered document in
    // the detail layer; the markdown text is parsed by the real `MarkdownBlock`
    // pipeline (remark/rehype) rather than a hand-typed `<h1>memory</h1>...`
    // fragment that never exercised it.
    const markdownMarkup = renderToStaticMarkup(
      createElement(MarkdownBlock, {
        className: "data-plane-markdown",
        text: "# memory\n\n## Concepts\n\n### Entry",
      }),
    );
    const page = await renderPage({
      markup: `${renderToStaticMarkup(createElement(Grid<"section">, { columns: "implicit", gap: "tight", as: "section", className: "data-plane-region", dangerouslySetInnerHTML: { __html: `<h2>Memory Index</h2>${markdownMarkup}` } }))}`,
      viewport: { height: 600, width: 1000 },
    });
    const sizes = await page.locator(".data-plane-region").evaluate((node) => ({
      host: Number.parseFloat(getComputedStyle(node.querySelector("h2")!).fontSize),
      h1: Number.parseFloat(getComputedStyle(node.querySelector("h1")!).fontSize),
      h2: Number.parseFloat(getComputedStyle(node.querySelector(".markdown-block h2")!).fontSize),
      h3: Number.parseFloat(getComputedStyle(node.querySelector("h3")!).fontSize),
    }));
    expect(sizes.h1).toBeLessThanOrEqual(sizes.host);
    expect(sizes.h2).toBeLessThanOrEqual(sizes.h1);
    expect(sizes.h3).toBeLessThanOrEqual(sizes.h2);
  });

  it("keeps Settings horizontal until the phone breakpoint", async () => {
    const markup = renderToStaticMarkup(createElement("main", null,
      createElement(SplitSurface, { className: "settings-layout", ...{ "data-phone-view": "detail" } },
        createElement(SplitSurfacePane, { as: "aside", className: "settings-rail", kind: "rail", label: "Settings sections" }),
        createElement(SplitSurfacePane, { as: "section", className: "settings-panel", kind: "detail" },
          createElement(SettingsRow, { children: "Control", label: "Label" }),
        ),
      ),
    ));
    const page = await renderPage({
      markup,
      viewport: { height: 600, width: 800 },
    });
    const columns = await page.locator(".setting-row").evaluate(
      (node) => getComputedStyle(node).gridTemplateColumns.split(" ").length,
    );
    expect(columns).toBe(2);
  });
});
