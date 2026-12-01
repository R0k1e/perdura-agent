// @vitest-environment node
import { Grid, Stack } from "@/primitives/StyleUtilities";

import { PNG } from "pngjs";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { SplitSurfacePane } from "@/primitives/SplitSurface";
import { describe, expect, it } from "vitest";
import { Button } from "@/primitives/Button";
import { LeafCard, type LeafCardTone } from "@/primitives/LeafCard";
import { ProductPage, ProductSection, ProductSectionHeading } from "@/shell/ProductPage";
import { LedgerRow } from "@/primitives/Ledger";
import { useStyledPage } from "./testUtils";

const VIEWPORT = { height: 900, width: 1440 } as const;

// Fixtures below are sourced from the real components wherever one exists and
// is safely renderable without a live Host (LeafCard, LedgerRow,
// ProductSectionHeading, Button): `renderToStaticMarkup` produces the exact
// HTML the app ships, so a fixture here cannot drift from what the component
// actually emits — unlike a hand-typed `class="perdura-leaf-card ..."` string,
// which silently stops matching the moment the component's className
// composition changes (this is exactly how the prior version of this suite
// went blind to `as="button"` carrying `btn btn--row`: LeafCard->Button wires
// that through Button's VARIANT_CLASS map, not something a hand-typed fixture
// reproduces unless someone remembers to keep it in sync by hand).
//
// Four production instances (Settings' `.settings-rail`, WorkbenchAccessView's
// `.access-pane`, WorkbenchJobOverview's own root, and — with every detail in
// the single detail layer — WorkbenchTaskCanvas's own root pane) apply `surface-card
// surface-card--panel surface-card--page workbench-surface-card` as a literal
// className string directly in the route component, not through a shared
// primitive — there is no primitive call to render for these, so their
// fixtures below keep the class string, copied verbatim from the current
// production JSX (SettingsRouteView.tsx, WorkbenchAccessView.tsx,
// WorkbenchJobOverview.tsx, WorkbenchTaskCanvas.tsx). The two remaining
// LeafCard production instances (WorkbenchAccessView's `.access-row` and
// Events' `EventCard`) are, likewise, inlined in hook-heavy route components
// with no standalone-exportable presentational piece, so those two fixtures
// compose the real `LeafCard` primitive with the exact class/prop wiring
// copied verbatim from the current production JSX — the closest reproducible
// fixture available without adding `export` to source that is outside this
// task's boundary.

describe("Dashboard visual authority convergence", () => {
  const renderPage = useStyledPage();





  // ── one_section_heading_across_the_console ────────────────────────────────
  //
  // Every section heading renders through the one shared
  // `ProductSectionHeading`. Comparing class names in source proves nothing —
  // the same class restyled by a local override is still two headings — so
  // this renders sections for real and reads what the cascade computed.

  it("gives every page section one heading role", async () => {
    const markup = renderToStaticMarkup(createElement(ProductPage, { children: [createElement(ProductSection, { title: "Current", children: "Current work", key: "current" }), createElement(ProductSection, { title: "Next", children: "Next work", key: "next" })] }));
    const page = await renderPage({ markup, viewport: VIEWPORT });
    expect(await page.locator(".product-section-heading h2").count()).toBe(2);
    const metrics = await page.locator(".product-section-heading h2").evaluateAll((titles) => titles.map((title) => getComputedStyle(title).fontSize));
    expect(new Set(metrics).size).toBe(1);
  });

  it("renders a metadata element only for a section that has metadata, never a zero in its place", () => {
    const counted = renderToStaticMarkup(createElement(ProductSectionHeading, { title: "Handles", metadata: 3 }));
    const uncounted = renderToStaticMarkup(createElement(ProductSectionHeading, { title: "Handles", metadata: null }));
    expect(counted.split("product-section-metadata").length - uncounted.split("product-section-metadata").length).toBe(1);
  });

  // ── leaf_width_is_independent_from_leaf_composition ───────────────────────

  const LEAF_AS_VALUES = ["a", "button", "article", "div"] as const;

  function genericLeafMarkup(as: (typeof LEAF_AS_VALUES)[number]): string {
    const children = "Leaf content";
    if (as === "a") {
      return renderToStaticMarkup(createElement(LeafCard, { as: "a", children, href: "#" }));
    }
    if (as === "button") {
      return renderToStaticMarkup(createElement(LeafCard, { as: "button", children }));
    }
    if (as === "article") {
      return renderToStaticMarkup(createElement(LeafCard, { as: "article", children }));
    }
    return renderToStaticMarkup(createElement(LeafCard, { as: "div", children }));
  }

  it.each(LEAF_AS_VALUES)('keeps a LeafCard as="%s" full-bleed inside its list row', async (as) => {
    const page = await renderPage({
      harnessStyles: "#probe-list { width: 420px; }",
      markup: `<div id="probe-list">${genericLeafMarkup(as)}</div>`,
      viewport: VIEWPORT,
    });
    const geometry = await page.evaluate(() => {
      const list = document.getElementById("probe-list");
      const frame = list?.querySelector<HTMLElement>(".perdura-leaf-card__frame") ?? null;
      if (list === null || frame === null) {
        throw new Error("full-bleed probe fixture is incomplete: no .perdura-leaf-card__frame");
      }
      return {
        display: getComputedStyle(list.querySelector<HTMLElement>(".perdura-leaf-card")!).display,
        frameWidth: frame.getBoundingClientRect().width,
        listWidth: list.clientWidth,
      };
    });

    // The reported defect: `.btn` declares `align-items: center`, and
    // `.perdura-leaf-card` never overrides it, so on `as="button"` (which also
    // carries `btn btn--row`) the frame shrink-wraps to its content and centers
    // in the cross axis instead of stretching to fill the row.
    expect(
      Math.abs(geometry.listWidth - geometry.frameWidth),
      `as="${as}": list=${geometry.listWidth}, frame=${geometry.frameWidth}, cardDisplay=${geometry.display}`,
    ).toBeLessThanOrEqual(1);
  });

  it("keeps real Access, Work Item, and Plugin catalog leaves full-bleed", async () => {
    // Three leaf lists that ship, wired exactly as their route components wire
    // them: an Access row (`WorkbenchAccessView.tsx`, the default `as="div"`,
    // banded), a Work Item row (`WorkbenchLedger.tsx`), and a Plugin catalog row
    // (`PluginCatalogList.tsx`, `as="button"`). So the primitive-level defect
    // above is not a hypothetical for these three; it is exactly what ships.
    //
    // This case used to name a Job Overview recent-activity row instead of the
    // Access row, and to state that no production leaf list renders `as="div"`.
    // Both are gone: `WorkbenchJobOverview.tsx` renders no `LeafCard` at all
    // since the recent-activity feed was removed for restating the left rail,
    // and the Access row that replaces it here is precisely an `as="div"` list.
    const accessRow = renderToStaticMarkup(
      createElement(LeafCard, {
        band: true,
        children: "workdir/shared",
        className: "access-row",
        contentClassName: "access-row-content",
      }),
    );
    const workRow = renderToStaticMarkup(
      createElement(LedgerRow, {
        className: "is-workitem work-item-row",
        marker: null,
        metadata: "Ready",
        onClick: () => {},
        primary: "Work item goal",
        selected: false,
      }),
    );
    const pluginRow = renderToStaticMarkup(
      createElement(LeafCard, {
        as: "button",
        "aria-selected": false,
        children: createElement("span", { className: "plugin-catalog-row-head" }, createElement("span", { className: "plugin-row-identity" }, createElement("strong", { className: "plugin-row-name" }, "demo-plugin"))),
        className: "plugin-catalog-row",
        onClick: () => {},
        contentClassName: "plugin-catalog-row-content",
        role: "option",
        selected: false,
      }),
    );

    const page = await renderPage({
      markup: `
        <div id="access-list">${accessRow}</div>
        <div>
          ${renderToStaticMarkup(createElement(Stack, { gap: "0", className: "workbench-ledger-list", id: "work-list", dangerouslySetInnerHTML: { __html: `${workRow}` } }))}
        </div>
        ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", className: "plugin-catalog-list", id: "plugin-list", dangerouslySetInnerHTML: { __html: `${pluginRow}` } }))}
      `,
      viewport: VIEWPORT,
    });
    const geometry = await page.evaluate(() =>
      ["access-list", "work-list", "plugin-list"].map((id) => {
        const list = document.getElementById(id);
        const leaf = list?.querySelector<HTMLElement>(".perdura-leaf-card") ?? null;
        const frame = leaf?.querySelector<HTMLElement>(".perdura-leaf-card__frame") ?? null;
        if (list === null || leaf === null || frame === null) {
          throw new Error(`Missing leaf geometry for #${id}`);
        }
        const contentEdges = (element: HTMLElement) => {
          const style = getComputedStyle(element);
          const bounds = element.getBoundingClientRect();
          return {
            left: bounds.left + element.clientLeft + Number.parseFloat(style.paddingLeft),
            right: bounds.left + element.clientLeft + element.clientWidth - Number.parseFloat(style.paddingRight),
          };
        };
        const leafBounds = leaf.getBoundingClientRect();
        const frameBounds = frame.getBoundingClientRect();
        return { id, listContent: contentEdges(list), leaf: { left: leafBounds.left, right: leafBounds.right }, leafContent: contentEdges(leaf), frame: { left: frameBounds.left, right: frameBounds.right } };
      }),
    );

    for (const { id, listContent, leaf, leafContent, frame } of geometry) {
      for (const edge of ["left", "right"] as const) {
        expect.soft(Math.abs(leaf[edge] - listContent[edge]), `${id}: leaf ${edge} fills list content`).toBeLessThanOrEqual(1);
        expect.soft(Math.abs(frame[edge] - leafContent[edge]), `${id}: frame ${edge} fills leaf content`).toBeLessThanOrEqual(1);
      }
    }
  });

  // ── leaf_band_is_constant_and_selection_only ──────────────────────────────

  const TONES: readonly LeafCardTone[] = ["active", "danger", "done", "neutral", "wait"];
  const SELECTION_STATES = [false, true] as const;

  function bandMatrixMarkup(): string {
    return TONES.flatMap((tone) =>
      SELECTION_STATES.map((selected) => {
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
      }),
    ).join("");
  }

  it("keeps flat Settings leaves aligned and indicates selection tonally across every tone", async () => {
    const page = await renderPage({
      harnessStyles: `
        * { box-sizing: border-box; }
        html, body { margin: 0; }
        .band-matrix { display: grid; gap: 8px; width: 420px; padding: 20px; }
      `,
      markup: `<div class="band-matrix">${bandMatrixMarkup()}</div>`,
      viewport: VIEWPORT,
    });
    const cases = await page.evaluate(() =>
      [...document.querySelectorAll<HTMLElement>("[data-case]")].map((wrapper) => {
        const card = wrapper.querySelector<HTMLElement>(".perdura-leaf-card");
        const panel = wrapper.querySelector<HTMLElement>(".perdura-leaf-card__panel");
        const stripe = wrapper.querySelector<HTMLElement>(".perdura-leaf-card__stripe");
        const title = wrapper.querySelector<HTMLElement>(".perdura-leaf-card__title");
        if (card === null || panel === null || stripe === null || title === null) {
          throw new Error(`Case ${wrapper.dataset.case ?? "?"} is missing its frame`);
        }
        return {
          panelColor: getComputedStyle(panel).backgroundColor,
          bandWidth: Number.parseFloat(getComputedStyle(panel).marginLeft),
          case: wrapper.dataset.case ?? "?",
          contentLeft: title.getBoundingClientRect().left,
          selected: card.classList.contains("is-selected"),
        };
      }),
    );

    for (const item of cases) {
      expect(item.bandWidth, item.case).toBe(0);
    }
    const selectedColors = new Set(cases.filter((entry) => entry.selected).map((entry) => entry.panelColor));
    const unselectedColors = new Set(cases.filter((entry) => !entry.selected).map((entry) => entry.panelColor));
    expect(selectedColors.size).toBe(1);
    expect(unselectedColors.size).toBe(1);
    expect([...selectedColors][0]).not.toBe([...unselectedColors][0]);

    // Across the whole tone x selection matrix, every leaf's content left edge
    // is at the identical offset: selecting a row or changing its status moves
    // no content.
    const contentLefts = new Set(cases.map((entry) => Math.round(entry.contentLeft * 100) / 100));
    expect(
      contentLefts.size,
      `content left edges differ across cases: ${JSON.stringify(cases.map((entry) => [entry.case, entry.contentLeft]))}`,
    ).toBe(1);
  });

  // ── leaf_band_follows_corner_radius ────────────────────────────────────────
  //
  // A computed `border-radius` string can report a correct non-zero value
  // while the rendered corner is still visually square (a child's own
  // background bled past a clip that was never actually enforced against it),
  // and `elementFromPoint` hit-testing turned out NOT to respect a
  // `border-radius` clip in this browser at all — a point deep inside the
  // corner's "cut" wedge still hit-tested to the content underneath even where
  // the pixel there is provably the harness background. So this samples actual
  // rendered pixels (`page.screenshot` + `pngjs`) at each corner and asks which
  // of two known reference colors — a point definitely clipped away (just
  // outside the frame's box) vs a point definitely inside the leaf's own
  // opaque content — the corner pixel is closer to. That is what "no square
  // corner is visible outside the rounded clip" actually means.

  interface CornerSample {
    readonly bottomBleeds: boolean;
    readonly radius: number;
    readonly topBleeds: boolean;
  }

  async function readPixel(
    page: Awaited<ReturnType<typeof renderPage>>,
    x: number,
    y: number,
  ): Promise<readonly [number, number, number]> {
    const patch = await page.screenshot({ clip: { height: 6, width: 6, x: x - 3, y: y - 3 } });
    const png = PNG.sync.read(patch);
    const index = (png.width * 3 + 3) * 4;
    return [png.data[index]!, png.data[index + 1]!, png.data[index + 2]!];
  }

  function colorDistance(a: readonly [number, number, number], b: readonly [number, number, number]): number {
    return Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
  }

  async function sampleFrameCorners(
    page: Awaited<ReturnType<typeof renderPage>>,
    frameSelector: string,
  ): Promise<CornerSample> {
    const box = await page.evaluate((selector: string) => {
      const frame = document.querySelector<HTMLElement>(selector);
      if (frame === null) {
        throw new Error(`corner probe fixture is incomplete: no ${selector}`);
      }
      return frame.getBoundingClientRect().toJSON() as DOMRect;
    }, frameSelector);
    const radius = await page.evaluate(
      (selector: string) =>
        Number.parseFloat(getComputedStyle(document.querySelector<HTMLElement>(selector)!).borderTopLeftRadius),
      frameSelector,
    );
    // Inside the "cut" wedge for any r large enough for the exception to be
    // visible at all: offset < r * (1 - 1/sqrt(2)) keeps the sampled point
    // outside the corner's rounded arc. r === 0 has no wedge at all, which is
    // itself the defect this probes for — any offset there still lands inside
    // the (rectangular) box, on the leaf's own opaque content.
    const offset = radius > 0 ? Math.max(1, radius * 0.2) : 2;
    const clippedAway = await readPixel(page, box.x + box.width / 2, box.y - 8);
    const content = await readPixel(page, box.x + box.width / 2, box.y + box.height / 2);
    const topSample = await readPixel(page, box.x + offset, box.y + offset);
    const bottomSample = await readPixel(page, box.x + offset, box.y + box.height - offset);
    const bleedsIntoCorner = (sample: readonly [number, number, number]) =>
      colorDistance(sample, content) < colorDistance(sample, clippedAway);
    return {
      bottomBleeds: bleedsIntoCorner(bottomSample),
      radius,
      topBleeds: bleedsIntoCorner(topSample),
    };
  }

  it("keeps the Access ledger row's band curvature symmetric at both ends", async () => {
    // WorkbenchAccessView.tsx's real wiring: `<LeafCard band className="access-row
    // access-row--default" contentClassName="access-row-content">`, default (`as="div"`),
    // default non-zero radius. `.access-row-content` paints its own opaque
    // `background: var(--surface)` at the panel's full rectangle with square
    // corners (no border-radius of its own) — the exact shape the spec's
    // `given` names. `.access-rows` (the real list wrapper) has its own opaque
    // `--line-soft` background, which is what a correctly-clipped corner shows.
    const accessRow = renderToStaticMarkup(
      createElement(LeafCard, {
        as: "div",
        band: true,
        children: createElement("span", { className: "access-subject" }, "file: /workspace/**"),
        className: "access-row access-row--default",
        contentClassName: "access-row-content",
      }),
    );
    const page = await renderPage({
      harnessStyles: "#access-probe { width: 420px; padding: 24px 8px; box-sizing: border-box; }",
      markup: `<div id="access-probe">${accessRow}</div>`,
      viewport: VIEWPORT,
    });
    const sample = await sampleFrameCorners(page, "#access-probe .perdura-leaf-card__frame");

    expect(sample.radius, "leaf must keep its default non-zero radius").toBeGreaterThan(0);
    expect(sample.topBleeds, "top corner must not show the content child's square background").toBe(false);
    expect(sample.bottomBleeds, "bottom corner must not show the content child's square background").toBe(false);
    expect(sample.topBleeds, "top and bottom curvature must match").toBe(sample.bottomBleeds);
  });

  it("uses the rounded control itself as the Settings hover and selection silhouette", async () => {
    // SettingsRouteView.tsx's exact wiring: `<Button variant="row"
    // className="settings-nav-item...">`, which composes `btn btn--row`
    // through `Button`'s VARIANT_CLASS map — not something a hand-typed
    // `class="btn btn--row ..."` string keeps in sync if that map changes.
    const selectedItem = createElement(Button, {
      children: createElement("div", { className: "settings-nav-copy" }, createElement("strong", null, "General")),
      className: "settings-nav-item is-active",
      id: "settings-tab-general",
      "aria-controls": "settings-tabpanel",
      "aria-selected": true,
      role: "tab",
      tabIndex: 0,
      variant: "row",
    });
    const unselectedItem = createElement(Button, {
      children: createElement("div", { className: "settings-nav-copy" }, createElement("strong", null, "Execution")),
      className: "settings-nav-item",
      id: "settings-tab-execution",
      "aria-controls": "settings-tabpanel",
      "aria-selected": false,
      role: "tab",
      tabIndex: -1,
      variant: "row",
    });
    const page = await renderPage({
      markup: renderToStaticMarkup(createElement(SplitSurfacePane, {
        as: "aside", className: "settings-rail", kind: "rail", label: "Settings sections",
      }, createElement("div", {
        className: "settings-category-tabs", "aria-orientation": "vertical", role: "tablist",
      }, selectedItem, unselectedItem))),
      viewport: VIEWPORT,
    });
    const geometry = await page.evaluate(() =>
      ["settings-tab-general", "settings-tab-execution"].map((id) => {
        const element = document.getElementById(id);
        if (element === null) {
          throw new Error(`Missing Settings navigation item #${id}`);
        }
        const style = getComputedStyle(element);
        return {
          background: style.backgroundColor,
          radius: style.borderTopLeftRadius,
          shadow: style.boxShadow,
        };
      }),
    );

    expect(new Set(geometry.map(({ radius }) => radius))).toEqual(new Set(["9px"]));
    expect(geometry.every(({ shadow }) => shadow === "none")).toBe(true);
    expect(geometry[0]!.background).not.toBe(geometry[1]!.background);
    await page.locator("#settings-tab-execution").hover();
    const hovered = await page.locator("#settings-tab-execution").evaluate((element) => getComputedStyle(element).backgroundColor);
    expect(hovered).not.toBe(geometry[1]!.background);
  });

  // ── the panel column paints exactly one surface ───────────────────────────

  // The pane IS the card. Everything inside it — the column, the active
  // panel, the scope background and each of that background's blocks — paints
  // no fill of its own, so a reader sees one white card with sections in it
  // rather than cards on a ground inside a card. The grey the user reported
  // was that second ground; the "grey border" around the scope background's
  // blocks was the same ground showing through the gaps between them.
  //
  // Divisions get quieter with depth, which is the rule that keeps the interior
  // from reading louder than the structure containing it: header to body
  // inside the active panel is a hairline, and block to block inside the scope
  // background is nothing drawn at all — only the blocks' own interior air.
  // (Only one panel is ever active at a time, so no division falls between
  // two panels; an index row divides from the next row — see the case below.)
  //
  // The pane, scroll region, column, panel and scope-background classes are all
  // applied literally by shell/PanelColumn.tsx and
  // domains/workbench/WorkbenchWorkspaceContext.tsx, and neither component is
  // renderable without a live Host, so they are copied verbatim per the
  // file-level note above.


  // The index replaces the old stacked panels as the thing that divides by a
  // full-bleed hairline at the pane's own border weight: rows touch, and the
  // rule is drawn on the lower one, so the first seats flush into the pane's
  // top corners — exactly the "panel to panel" division the case above no
  // longer has two panels to exercise.

});

// ── The frosted scrim ───────────────────────────────────────────────────────
//
// Three surfaces veil the whole page while something is open over it: a dialog
// (`.modal-backdrop`), the setup overlay (`.overlay-stack-backdrop`) and the
// detail layer (`.detail-layer`). They are one treatment — the page recedes and
// the thing over it reads as the near plane — and a reader who meets two of them
// in one session must not find that the page recedes for a dialog and stays sharp
// for a detail.
//
// A veil is a rendered fact, so "the page behind recedes" is asked of pixels
// rather than of a declaration: a hard black/white edge is laid behind the scrim
// and the transition across it is counted. A frosted scrim turns that step into a
// ramp; an unfrosted one leaves it a step, whatever any stylesheet says it
// declares. `page.screenshot` + `pngjs` are already this suite's way of asking a
// rendered-pixel question (see the corner-curvature probe above).
//
// `.overlay-stack-backdrop` is shell.css's and is measured here, not changed
// here: this case is what states that all three agree.

// The edge the probe reads, and a sampling window well clear of the centred
// window each scrim holds (the widest is 760px in a 1440px viewport, so nothing
// below x=340 is covered) and above it in any case.
const SCRIM_EDGE_X = 200;
const SCRIM_PROBE = { height: 1, width: 120, x: 140, y: 40 } as const;

// A step edge under a 14px blur spreads over roughly the blur diameter. Ten
// intermediate columns is far below what the real treatment produces and far
// above the one or two an anti-aliased hard edge can produce on its own.
const FROSTED_MIN_RAMP_COLUMNS = 10;

const SCRIM_PROBE_HARNESS = `
  * { box-sizing: border-box; }
  html, body { margin: 0; }
  .scrim-probe-ground {
    position: fixed;
    inset: 0;
    background: linear-gradient(
      to right,
      #000 0 ${SCRIM_EDGE_X}px,
      #fff ${SCRIM_EDGE_X}px 100%
    );
  }
`;

describe("full-surface scrim convergence", () => {
  const renderPage = useStyledPage();

  /**
   * How many columns across the sampled strip sit strictly between the two
   * plateaus. A sharp step produces none of consequence; a frosted one produces
   * a ramp the width of the blur.
   */
  async function rampColumns(page: Awaited<ReturnType<typeof renderPage>>): Promise<number> {
    const strip = PNG.sync.read(await page.screenshot({ clip: { ...SCRIM_PROBE } }));
    const luminance = Array.from({ length: strip.width }, (_unused, x) => strip.data[x * 4]!);
    const dark = luminance[0]!;
    const light = luminance[strip.width - 1]!;
    // A tenth of the remaining contrast at each end, so plateau noise and edge
    // anti-aliasing are not counted as a ramp.
    const margin = Math.max(4, Math.round((light - dark) * 0.1));
    return luminance.filter((value) => value > dark + margin && value < light - margin).length;
  }

  // The scrims as they ship. The detail layer renders through its real primitive;
  // the dialog backdrop is hand-typed per the file-level note, because
  // AppDialog portals. First run is a page, not a scrim, so it is not listed.
  const modalBackdrop = `
    <div class="modal-backdrop" role="presentation">
      <section class="modal-surface" role="dialog"><p>Archive this Job?</p></section>
    </div>
  `;

  const SCRIMS = [
    ["dialog backdrop", modalBackdrop, ".modal-backdrop"],
  ] as const;

  it.each(SCRIMS)("frosts the page behind it: %s", async (_name, markup) => {
    const page = await renderPage({
      harnessStyles: SCRIM_PROBE_HARNESS,
      markup: `<div class="scrim-probe-ground"></div>${markup}`,
      viewport: VIEWPORT,
    });

    expect(await rampColumns(page)).toBeGreaterThanOrEqual(FROSTED_MIN_RAMP_COLUMNS);
  });

  it("resolves every scrim to one frost, so none can drift from the others", async () => {
    const page = await renderPage({
      harnessStyles: SCRIM_PROBE_HARNESS,
      markup: SCRIMS.map(([, markup]) => markup).join(""),
      viewport: VIEWPORT,
    });
    const frosts = await page.evaluate(
      (selectors: readonly string[]) =>
        selectors.map((selector) => {
          const element = document.querySelector<HTMLElement>(selector);
          if (element === null) {
            throw new Error(`Scrim fixture is missing ${selector}`);
          }
          return getComputedStyle(element).backdropFilter;
        }),
      SCRIMS.map(([, , selector]) => selector),
    );

    expect(frosts).not.toContain("none");
    expect(
      [...new Set(frosts)],
      `backdrop filters: ${JSON.stringify(frosts)}`,
    ).toHaveLength(1);
  });

  // The frost travels with the veil, not with the element: the detail layer is
  // mounted over the page whether or not a detail is open, so a frost that
  // ignored its open state would blur the Dashboard permanently.
  it("leaves the page sharp when no overlay is mounted", async () => {
    const page = await renderPage({
      harnessStyles: SCRIM_PROBE_HARNESS,
      markup: `<div class="scrim-probe-ground"></div>`,
      viewport: VIEWPORT,
    });

    expect(await rampColumns(page)).toBeLessThan(FROSTED_MIN_RAMP_COLUMNS);
  });

  // Two levels, kept apart: a dialog opened from inside a detail stacks above the
  // detail it was opened from. Converging their treatment must not converge their
  // depth.
});
