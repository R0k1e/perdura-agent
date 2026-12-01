// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { SplitSurface, SplitSurfacePane } from "./SplitSurface";
import { SurfaceEmptyState } from "./SurfaceEmptyState";
import { SectionEmptyNote } from "./SectionEmptyNote";
import { LoadingIndicator } from "./LoadingIndicator";
import { AppDialog } from "./dialog/AppDialog";
import { ProductPage, ProductSection } from "@/shell/ProductPage";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "@/styles/testUtils";

// Every real nesting shape a lone empty state appears in. The guarantee under
// test belongs to the primitive, not to any one of these hosts: whatever row
// template or content alignment a container declares, an empty state that is
// its only child claims the whole container and centres in it.
//
//  - rail detail: placed directly in a fill-height card
//  - files content: wrapped in a scroll body inside the same kind of card
const FIXTURE = renderToStaticMarkup(createElement("div", { style: { height: "540px" }, children: createElement(SplitSurface, { children: ["rail", "detail"].map((kind) => createElement(SplitSurfacePane, { key: kind, kind: kind === "rail" ? "rail" : "detail", label: kind, children: createElement(SurfaceEmptyState, { icon: "icon", title: "Select an item", body: "Select a recorded item to inspect." }) })) }) }));

describe("SurfaceEmptyState layout", () => {
  const renderPage = useStyledPage();

  it("centers a lone empty state within every host it appears in", async () => {
    const page = await renderPage({
      harnessStyles: "* { box-sizing: border-box; } html, body { margin: 0; }",
      markup: FIXTURE,
      viewport: { height: 900, width: 1440 },
    });

    const offsets = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>(".rail-detail-pane")].map((host) => {
        const empty = host.querySelector<HTMLElement>(".surface-empty-state");
        if (empty === null) {
          throw new Error(`Host ${host.dataset.emptyHost ?? "?"} has no empty state.`);
        }
        const hostBounds = host.getBoundingClientRect();
        const emptyBounds = empty.getBoundingClientRect();
        return {
          host: host.getAttribute("aria-label") ?? "?",
          drift:
            Math.round(
              Math.abs(
                emptyBounds.top
                + emptyBounds.height / 2
                - (hostBounds.top + hostBounds.height / 2),
              ) * 100,
            ) / 100,
        };
      }),
    );

    expect(offsets.map((offset) => offset.host)).toEqual(["rail", "detail"]);
    // The regression is top-alignment: the state collapses into its host's
    // first `auto` row, or is pinned by `align-content: start`, so its centre
    // sits far above the host's. Centred, the two centres coincide.
    const offCentre = offsets.filter((offset) => offset.drift > 2);
    expect(offCentre).toEqual([]);
  });

  it("keeps the two rail panes on one vertical axis", async () => {
    const page = await renderPage({
      harnessStyles: "* { box-sizing: border-box; } html, body { margin: 0; }",
      markup: FIXTURE,
      viewport: { height: 900, width: 1440 },
    });

    const centres = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>(".rail-detail-pane")].map((pane) => {
        const empty = pane.querySelector<HTMLElement>(".surface-empty-state");
        if (empty === null) {
          throw new Error("A rail pane has no empty state.");
        }
        const bounds = empty.getBoundingClientRect();
        return bounds.top + bounds.height / 2;
      }),
    );

    expect(centres).toHaveLength(2);
    expect(Math.abs((centres[0] ?? 0) - (centres[1] ?? 0))).toBeLessThanOrEqual(0.5);
  });
});

// The placement rule, by what a state is rather than by its host: a
// region-level state (a page body without its own heading) centres in the
// visible region left to it; a section-level note starts at its heading's
// inset; every dialog hangs from one top offset whatever its body holds.
describe("placement rule", () => {
  const renderPage = useStyledPage();
  const harnessStyles = "* { box-sizing: border-box; } html, body { margin: 0; } .harness { display: flex; flex-direction: column; height: 720px; }";

  it.each([false, true])("centres a region-level empty state below the page navigation (fill page: %s)", async (fill) => {
    const markup = renderToStaticMarkup(createElement("div", { className: "harness" }, createElement(ProductPage, { fill, children: [createElement("nav", { key: "nav", className: "harness-nav", style: { height: "48px" } }, "Pages"), createElement(SurfaceEmptyState, { key: "empty", icon: "icon", title: "Nothing here yet" })] })));
    const page = await renderPage({ harnessStyles, markup, viewport: { height: 900, width: 1440 } });
    const geometry = await page.evaluate(() => {
      const scroller = document.querySelector<HTMLElement>(".product-page")!.getBoundingClientRect();
      const canvas = document.querySelector<HTMLElement>(".product-page-canvas")!;
      const nav = document.querySelector<HTMLElement>(".harness-nav")!.getBoundingClientRect();
      const empty = document.querySelector<HTMLElement>(".surface-empty-state")!;
      const bounds = empty.getBoundingClientRect();
      const children = [...empty.children].map((child) => child.getBoundingClientRect());
      const contentTop = Math.min(...children.map((child) => child.top));
      const contentBottom = Math.max(...children.map((child) => child.bottom));
      const canvasBottom = canvas.getBoundingClientRect().bottom - Number.parseFloat(getComputedStyle(canvas).paddingBottom);
      return { drift: Math.abs((contentTop + contentBottom) / 2 - (bounds.top + bounds.bottom) / 2), startsBelowNav: bounds.top >= nav.bottom - 0.5, gapToCanvasEnd: Math.abs(canvasBottom - bounds.bottom), canvasFillsPage: Math.abs(canvas.getBoundingClientRect().bottom - scroller.bottom) };
    });
    expect(geometry.drift).toBeLessThanOrEqual(2);
    expect(geometry.startsBelowNav).toBe(true);
    expect(geometry.gapToCanvasEnd).toBeLessThanOrEqual(1);
    expect(geometry.canvasFillsPage).toBeLessThanOrEqual(1);
  });

  it("starts a section-level note under its heading at the section inset", async () => {
    const markup = renderToStaticMarkup(createElement(ProductPage, { children: createElement(ProductSection, { title: "References", children: createElement(SectionEmptyNote, { statement: "No references yet." }) }) }));
    const page = await renderPage({ harnessStyles, markup, viewport: { height: 900, width: 1440 } });
    const geometry = await page.evaluate(() => {
      const heading = document.querySelector<HTMLElement>(".product-section-heading h2")!.getBoundingClientRect();
      const note = document.querySelector<HTMLElement>(".section-empty-note > span")!.getBoundingClientRect();
      return { inset: Math.abs(note.left - heading.left), below: note.top >= heading.bottom };
    });
    expect(geometry.inset).toBeLessThanOrEqual(0.5);
    expect(geometry.below).toBe(true);
  });

  it("anchors every dialog at one top offset before and after its body loads", async () => {
    const dialog = (props: { className?: string; heightTier: "confirm" | "document"; body: ReturnType<typeof createElement> }) => renderToStaticMarkup(createElement(AppDialog, { open: true, onClose: () => undefined, title: "Dialog", className: props.className, heightTier: props.heightTier, children: props.body }));
    const tops: number[] = [];
    for (const markup of [
      dialog({ heightTier: "confirm", body: createElement("p", null, "Close this work?") }),
      dialog({ heightTier: "document", body: createElement(LoadingIndicator, { layout: "block" }) }),
      dialog({ heightTier: "document", body: createElement("div", null, Array.from({ length: 24 }, (_, index) => createElement("p", { key: index }, `Result ${index}`))) }),
      dialog({ className: "personal-search", heightTier: "document", body: createElement(LoadingIndicator, { layout: "block" }) }),
    ]) {
      const page = await renderPage({ harnessStyles, markup, viewport: { height: 900, width: 1440 } });
      const geometry = await page.evaluate(() => {
        const surface = document.querySelector<HTMLElement>(".modal-surface")!.getBoundingClientRect();
        return { top: surface.top, centre: surface.left + surface.width / 2, bottom: surface.bottom };
      });
      expect(Math.abs(geometry.centre - 720)).toBeLessThanOrEqual(1);
      expect(geometry.bottom).toBeLessThanOrEqual(900);
      tops.push(geometry.top);
    }
    expect(new Set(tops.map((top) => Math.round(top))).size).toBe(1);
  });
});
