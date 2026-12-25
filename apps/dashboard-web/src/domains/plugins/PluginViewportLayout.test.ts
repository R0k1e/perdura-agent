// @vitest-environment node
import { Cluster, Grid, Inline, Row } from "@/primitives/StyleUtilities";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Button } from "@/primitives/Button";
import { PluginCatalogList } from "./PluginCatalogList";
import { PluginCatalogToolbar } from "./PluginCatalogToolbar";
import { buildPluginCatalogFilterOptions, DEFAULT_PLUGIN_CATALOG_FILTERS } from "./PluginsRouteFilterOptions";
import { PluginSettingsBrowser } from "./PluginSettingsBrowser";
import { SplitSurfacePane, SplitSurface } from "@/primitives/SplitSurface";
import { useStyledPage } from "@/styles/testUtils";

// The catalog head as InstancePluginSettingsSurface renders it, from the real
// components: the heading with Browse plugins, one search input, and the
// status filter.
const CATALOG_HEAD_FIXTURE = renderToStaticMarkup(createElement(PluginSettingsBrowser, {
  scope: "instance",
  detailOpen: false,
  actions: createElement(Button, { className: "plugin-package-import", size: "sm", variant: "primary" }, "Browse plugins"),
  toolbar: createElement("div", { className: "plugin-catalog-head" }, createElement(PluginCatalogToolbar, {
    filters: DEFAULT_PLUGIN_CATALOG_FILTERS,
    onFiltersChange: () => undefined,
    onSearchQueryChange: () => undefined,
    options: buildPluginCatalogFilterOptions([{
      name: "every-type",
      latest_version: "1.0.0",
      versions: [{
        version: "1.0.0", content_digest: "a".repeat(64), description: "Every type", display_description: "Every type",
        artifact_location: "builtin" as const, components: [], removable: false, core: false,
        surfaces: ["tool" as const, "skill" as const, "provider" as const, "im" as const, "ui" as const, "hook" as const],
      }],
    }], { instance: [] }),
    searchQuery: "",
  })),
  list: null,
  detail: null,
}));

// Both dropdowns are the real shared `Select` primitive's rendered shape
// (`.select.is-block` wrapping a `.select__control` trigger button), never a
// raw `<select>` -- matching what `PluginExternalImportPanel` actually mounts
// for the source and kind filters.
const SELECT_TRIGGER_FIXTURE = (value: string) => `
  <div class="select is-block">
    <div class="select-control-wrap">
      <button type="button" class="field select__control is-compact is-block select-trigger">
        <span class="select-trigger__value">${value}</span>
      </button>
      <svg class="select__caret" width="13" height="13"></svg>
    </div>
  </div>
`;

const IMPORT_DIALOG_FIXTURE = `
  <section class="modal-surface plugin-external-import-surface" role="dialog">
    <header class="dialog-head"><div><h2>Add plugins</h2></div><button type="button">×</button></header>
    <div class="dialog-body plugin-external-import-dialog">
      ${renderToStaticMarkup(createElement(Row<"nav">, { gap: "normal", as: "nav", className: "plugin-external-import-modes", dangerouslySetInnerHTML: { __html: `<button type="button">Search plugins</button><button type="button">Upload ZIP</button>` } }))}
      ${renderToStaticMarkup(createElement(SplitSurface, { className: "plugin-external-split" },
        createElement(SplitSurfacePane, {
          className: "plugin-external-search-view", kind: "rail", label: "Search plugins",
          dangerouslySetInnerHTML: { __html: `
        ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", gap: "tight", className: "plugin-external-list-tools", dangerouslySetInnerHTML: { __html: `
          <label class="search-field"><input type="search" placeholder="Search plugins" /></label>
          ${SELECT_TRIGGER_FIXTURE("All sources")}
          ${SELECT_TRIGGER_FIXTURE("All kinds")}
          <button type="button">Rescan</button>
        ` } }))}
        ${renderToStaticMarkup(createElement(Row, { align: "start", gap: "normal", className: "plugin-external-status-row", dangerouslySetInnerHTML: { __html: `
          ${renderToStaticMarkup(createElement(Row, { align: "center", gap: "tight", className: "plugin-external-source-health", dangerouslySetInnerHTML: { __html: `<span>Codex · 2</span><span>Claude Code · unavailable</span>` } }))}
          ${renderToStaticMarkup(createElement(Row, { align: "center", gap: "tight", className: "plugin-external-selection-row", dangerouslySetInnerHTML: { __html: `<span>1 selected</span><button type="button">Select ready</button>` } }))}
        ` } }))}
        ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "0", className: "plugin-external-candidate-list", dangerouslySetInnerHTML: { __html: `
          ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", align: "center", gap: "normal", className: "plugin-external-candidate-row", dangerouslySetInnerHTML: { __html: `
            <input type="checkbox" />
            ${renderToStaticMarkup(createElement(Grid<"button">, { as: "button", type: "button", columns: "implicit", align: "center", gap: "normal", className: "plugin-external-candidate-open", dangerouslySetInnerHTML: { __html: `
            ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "tight", as: "span", className: "plugin-external-candidate-copy", dangerouslySetInnerHTML: { __html: `<strong>deliberately-long-plugin-name</strong><span>Description that remains readable without forcing the status into metadata.</span><span>Codex · v1.0.0</span>` } }))}
            ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "tight", as: "span", className: "plugin-external-candidate-badges", dangerouslySetInnerHTML: { __html: `
              ${renderToStaticMarkup(createElement(Inline, { as: "span", className: "plugin-external-candidate-kind badge" }, "Marketplace"))}
              ${renderToStaticMarkup(createElement(Inline, { as: "span", className: "plugin-external-candidate-status badge is-active" }, "Ready"))}
            ` } }))}
            ` } }))}
          ` } }))}
        ` } }))}
        ` },
        }),
      ))}
    </div>
    <footer class="dialog-actions"><button type="button">Close</button><button type="button">Import selected</button></footer>
  </section>
`;

// The catalog/detail master-detail pane as InstancePluginSettingsSurface actually wires it
// (InstancePluginSettingsSurface.tsx): SplitSurface carrying `plugin-rail-detail` plus
// the real `compactMode="master-detail"` behavior, and two SplitSurfacePanes
// (default `surface="panel"`, the only surface value any production call site
// ever passes) carrying `plugin-catalog-pane` / `plugin-detail-region`. Hand-typing
// `class="rail-detail-pane rail-detail-pane--rail plugin-catalog-pane"` silently
// dropped the `surface-card surface-card--panel surface-card--page
// workbench-surface-card` classes the primitive actually emits.
const CENTER_FRAME_RAIL_DETAIL = renderToStaticMarkup(createElement(PluginSettingsBrowser, {
  scope: "instance",
  detailOpen: false,
  toolbar: createElement("div", { className: "plugin-catalog-head", style: { height: "100px" } }),
  list: createElement("div", { style: { height: "1800px" } }),
  detail: createElement("div", { style: { height: "1800px" } }),
}));

describe("Plugin viewport layout", () => {
  const renderPage = useStyledPage();

  it("uses master-detail browsing when a wide viewport allocates a narrow Settings region", async () => {
    const page = await renderPage({ viewport: { width: 1440, height: 900 }, harnessStyles: "html, body { margin: 0; } .allocated-settings-region { width: 800px; height: 700px; display: flex; }", markup: `<div class="allocated-settings-region">${CENTER_FRAME_RAIL_DETAIL}</div>` });
    expect(await page.locator(".plugin-detail-region").isVisible()).toBe(false);
    expect(await page.locator(".plugin-catalog-pane").isVisible()).toBe(true);
    await page.locator(".plugin-rail-detail").evaluate((element) => element.setAttribute("data-detail-open", "true"));
    expect(await page.locator(".plugin-detail-region").isVisible()).toBe(true);
    expect(await page.locator(".plugin-catalog-pane").isVisible()).toBe(false);
  });

  it("allocates the remaining center-frame height to independently scrolling panes", async () => {
    const page = await renderPage({
      viewport: { height: 1200, width: 1600 },
      harnessStyles: `
        * { box-sizing: border-box; }
        html, body { height: 100%; margin: 0; }
        .workspace-center-frame {
          display: flex;
          flex-direction: column;
          width: 100%;
          height: 100%;
          min-height: 0;
          padding: 32px 56px 28px;
        }
      `,
      markup: `
        <div class="workspace-center-frame">
          ${CENTER_FRAME_RAIL_DETAIL}
        </div>
      `,
    });

    const layout = await page.evaluate(() => {
        const frame = document.querySelector<HTMLElement>(".workspace-center-frame");
        const toolbar = document.querySelector<HTMLElement>(".plugin-catalog-head");
        const shell = document.querySelector<HTMLElement>(".plugins-shell");
        const masterDetail = document.querySelector<HTMLElement>(".rail-detail-surface");
        const catalogPane = document.querySelector<HTMLElement>(".plugin-catalog-scroll");
        const detailPane = document.querySelector<HTMLElement>(".plugin-detail-region");
        if (
          frame === null ||
          toolbar === null ||
          shell === null ||
          masterDetail === null ||
          catalogPane === null ||
          detailPane === null
        ) {
          throw new Error("Plugin viewport fixture is incomplete");
        }
        const frameRect = frame.getBoundingClientRect();
        const toolbarRect = toolbar.getBoundingClientRect();
        const shellRect = shell.getBoundingClientRect();
        const masterDetailRect = masterDetail.getBoundingClientRect();
        return {
          actualBottom: masterDetailRect.bottom,
          expectedBottom: frameRect.bottom - Number.parseFloat(getComputedStyle(frame).paddingBottom),
          catalogOverflowY: getComputedStyle(catalogPane).overflowY,
          detailOverflowY: getComputedStyle(detailPane).overflowY,
          toolbarBottom: toolbarRect.bottom,
          toolbarWidth: toolbarRect.width,
          shellWidth: shellRect.width,
          masterDetailTop: masterDetailRect.top,
        };
      });

      expect(layout.actualBottom).toBeCloseTo(layout.expectedBottom, 0);
      expect(layout.catalogOverflowY).toBe("auto");
      expect(layout.detailOverflowY).toBe("auto");
      expect(layout.toolbarWidth).toBeCloseTo(layout.shellWidth, 0);
      expect(layout.toolbarBottom).toBeLessThanOrEqual(layout.masterDetailTop);
  });

  // The heading carries Browse plugins on its right, then one search input
  // with the status filter beside it. `textContent` cannot see a control that
  // wrapped onto another line, and neither can a declaration: only the resolved
  // boxes can.
  it("seats the action beside the title, then search with the status filter beside it", async () => {
    const page = await renderPage({
      harnessStyles: `
        * { box-sizing: border-box; }
        html, body { margin: 0; }
        .plugins-shell { width: 802px; }
      `,
      markup: CATALOG_HEAD_FIXTURE,
      viewport: { height: 900, width: 1280 },
    });

    const head = await page.evaluate(() => {
      const box = (selector: string) => {
        const element = document.querySelector<HTMLElement>(selector);
        if (element === null) throw new Error(`Plugin catalog head fixture lacks ${selector}`);
        return element.getBoundingClientRect();
      };
      const title = box(".plugin-settings-header h2");
      const action = box(".plugin-package-import");
      const search = box(".search-field");
      const filter = box(".plugin-status-filter");
      const segments = [...document.querySelectorAll<HTMLElement>(".plugin-status-filter > button")].map((segment) => segment.getBoundingClientRect());
      return {
        actionBesideTitle: action.left > title.right && action.top < title.bottom && action.bottom > title.top,
        searchBelowHeading: search.top >= Math.max(title.bottom, action.bottom),
        segmentCount: segments.length,
        segmentsOnOneLine: segments.every((segment) => Math.abs(segment.top - segments[0]!.top) < 1),
        filterBesideSearch: filter.left >= search.right && filter.top < search.bottom && filter.bottom > search.top,
      };
    });
    expect(head).toEqual({
      actionBesideTitle: true,
      searchBelowHeading: true,
      segmentCount: 3,
      segmentsOnOneLine: true,
      filterBesideSearch: true,
    });
  });

  it("gives search its own line and starts the status filter below it at 390px", async () => {
    const page = await renderPage({
      harnessStyles: `
        * { box-sizing: border-box; }
        html, body { margin: 0; }
        .plugins-shell { width: 358px; }
      `,
      markup: CATALOG_HEAD_FIXTURE,
      viewport: { height: 844, width: 390 },
    });

    const narrow = await page.evaluate(() => {
      const toolbar = document.querySelector<HTMLElement>(".plugin-catalog-toolbar")!.getBoundingClientRect();
      const search = document.querySelector<HTMLElement>(".search-field")!.getBoundingClientRect();
      const filter = document.querySelector<HTMLElement>(".plugin-status-filter")!;
      const segments = [...filter.children].map((segment) => segment.getBoundingClientRect());
      return {
        searchFullWidth: Math.abs(search.width - toolbar.width) < 1,
        filterBelowSearch: filter.getBoundingClientRect().top >= search.bottom,
        filterStartsAtSearch: Math.abs(filter.getBoundingClientRect().left - search.left) < 1,
        segmentsOnOneLine: segments.every((segment) => Math.abs(segment.top - segments[0]!.top) < 1),
      };
    });
    expect(narrow).toEqual({
      searchFullWidth: true,
      filterBelowSearch: true,
      filterStartsAtSearch: true,
      segmentsOnOneLine: true,
    });
  });

  it("keeps the catalog head free of horizontal scroll at every width", async () => {
    for (const width of [1180, 802, 358]) {
      const page = await renderPage({
        harnessStyles: `
          * { box-sizing: border-box; }
          html, body { margin: 0; }
          .plugins-shell { width: ${width}px; }
        `,
        markup: CATALOG_HEAD_FIXTURE,
        viewport: { height: 900, width: 1440 },
      });

      const overflowing = await page.evaluate(() =>
        [
          ...document.querySelectorAll<HTMLElement>(
            ".plugins-shell, .plugin-settings-header, .plugin-catalog-head, .plugin-status-filter",
          ),
        ]
          .filter((element) => element.scrollWidth > element.clientWidth + 1)
          .map((element) => `${element.className} ${element.scrollWidth}px in ${element.clientWidth}px`),
      );

      expect(overflowing, `shell width ${width}px`).toEqual([]);
    }
  });

  it("uses one compact master-detail pane without changing the content structure", async () => {
    // Same primitives as the fixture above, without a domain `className` on
    // either the surface or the panes — this test exercises SplitSurface's
    // own compact-mode toggling, not a specific domain's wiring of it.
    const compactRailDetail = renderToStaticMarkup(
      createElement(
        SplitSurface,
        { compactMode: "master-detail", detailOpen: false },
        createElement(SplitSurfacePane, { kind: "rail", label: "Catalog" }, "catalog"),
        createElement(SplitSurfacePane, { kind: "detail", label: "Detail" }, "detail"),
      ),
    );
    const page = await renderPage({
      viewport: { height: 900, width: 800 },
      harnessStyles: `
        * { box-sizing: border-box; }
        html, body { height: 100%; margin: 0; }
      `,
      markup: compactRailDetail,
    });

    const compactState = async () => page.evaluate(() => {
        const surface = document.querySelector<HTMLElement>(".rail-detail-surface");
        const rail = document.querySelector<HTMLElement>(".rail-detail-pane--rail");
        const detail = document.querySelector<HTMLElement>(".rail-detail-pane--detail");
        if (surface === null || rail === null || detail === null) {
          throw new Error("Compact rail-detail fixture is incomplete");
        }
        return {
          childCount: surface.children.length,
          detailDisplay: getComputedStyle(detail).display,
          railDisplay: getComputedStyle(rail).display,
        };
      });

      // What compact master-detail owns is which pane is hidden, and the rules
      // that express it only ever set `display: none`. The keyword a shown pane
      // resolves to is not this primitive's to decide — SplitSurfacePane's default
      // panel surface carries `workbench-surface-card`, which makes it `grid`.
      // The previous expectation of `block` was never true of the real
      // component; it was true of a hand-written fixture that omitted the
      // classes the component emits, which is why it survived unnoticed.
      const compactRail = await compactState();
      expect(compactRail.childCount).toBe(2);
      expect(compactRail.detailDisplay).toBe("none");
      expect(compactRail.railDisplay).not.toBe("none");

      await page.locator(".rail-detail-surface").evaluate((surface) => {
        surface.setAttribute("data-detail-open", "true");
      });

      const compactDetail = await compactState();
      expect(compactDetail.childCount).toBe(2);
      expect(compactDetail.railDisplay).toBe("none");
      expect(compactDetail.detailDisplay).not.toBe("none");
  });

  it.each([390, 1440])("keeps complete catalog names and a one-line description inside a bounded scroll pane at %spx", async (width) => {
    const families = Array.from({ length: 12 }, (_, index) => ({
      name: index === 0 ? "claude-code-provider" : `a-deliberately-long-package-identifier-${index}`,
      latest_version: "10.20.30",
      versions: [{
        version: "10.20.30", content_digest: "a".repeat(64),
        description: "A complete description long enough to need more than one line in the narrow catalog pane.",
        display_description: "A complete description long enough to need more than one line in the narrow catalog pane.",
        artifact_location: "builtin" as const, components: [], removable: false, core: false,
        surfaces: ["tool" as const],
      }],
    }));
    const catalog = renderToStaticMarkup(createElement(PluginCatalogList, { families, selectedName: families[0]!.name, onSelect: () => undefined }));
    const page = await renderPage({
      viewport: { height: 900, width },
      harnessStyles: "html, body { margin: 0; } .plugin-catalog-scroll { width: 300px; max-width: 100%; height: 50vh; }",
      markup: `<div class="plugin-catalog-scroll">${catalog}</div>`,
    });
    const layout = await page.evaluate(() => {
      const pane = document.querySelector<HTMLElement>(".plugin-catalog-scroll")!;
      const rows = [...pane.querySelectorAll<HTMLButtonElement>('[role="option"]')];
      return {
        paneBounded: pane.getBoundingClientRect().bottom <= innerHeight,
        scrolls: pane.scrollHeight > pane.clientHeight && getComputedStyle(pane).overflowY === "auto",
        horizontalOverflow: pane.scrollWidth > pane.clientWidth,
        identityFont: getComputedStyle(pane.querySelector(".plugin-row-id")!).fontFamily,
        rows: rows.map(row => ({
          width: row.getBoundingClientRect().width,
          height: row.getBoundingClientRect().height,
          fields: [...row.querySelectorAll<HTMLElement>(".plugin-row-name, .plugin-row-id")].map(field => ({
            className: field.className,
            text: field.textContent,
            clipped: field.scrollHeight > field.clientHeight || field.scrollWidth > field.clientWidth,
          })),
          descriptionLines: Math.round(row.querySelector(".plugin-row-desc")!.getBoundingClientRect().height / parseFloat(getComputedStyle(row.querySelector(".plugin-row-desc")!).lineHeight)),
          descriptionEllipsis: getComputedStyle(row.querySelector(".plugin-row-desc")!).textOverflow,
          nameLeft: row.querySelector(".plugin-row-name")!.getBoundingClientRect().left,
          descriptionLeft: row.querySelector(".plugin-row-desc")!.getBoundingClientRect().left,
        })),
      };
    });
    expect(layout.paneBounded).toBe(true);
    expect(layout.scrolls).toBe(true);
    expect(layout.horizontalOverflow).toBe(false);
    expect(layout.identityFont).toContain("Geist Mono");
    expect(layout.rows).toHaveLength(families.length);
    for (const row of layout.rows) {
      expect(row.width).toBeLessThanOrEqual(300);
      expect(row.height).toBeGreaterThanOrEqual(44);
      expect(row.descriptionLines).toBe(1);
      expect(row.descriptionEllipsis).toBe("ellipsis");
      expect(row.nameLeft).toBe(layout.rows[0]!.nameLeft);
      expect(row.descriptionLeft).toBe(row.nameLeft);
      expect(row.fields.filter(field => field.text === "" || field.clipped)).toEqual([]);
    }
    await page.locator('[role="option"]').last().scrollIntoViewIfNeeded();
    await expect(page.locator('[role="option"]').last().isVisible()).resolves.toBe(true);
    expect(await page.locator(".plugin-catalog-scroll").evaluate(element => element.scrollTop)).toBeGreaterThan(0);
  });

  it("keeps the import dialog width while aligning its internal tool, status, and candidate rows", async () => {
    const page = await renderPage({
      viewport: { height: 900, width: 1200 },
      harnessStyles: `
        * { box-sizing: border-box; }
        html, body { height: 100%; margin: 0; }
      `,
      markup: IMPORT_DIALOG_FIXTURE,
    });

    const layout = await page.evaluate(() => {
      const surface = document.querySelector<HTMLElement>(".plugin-external-import-surface");
      const tools = document.querySelector<HTMLElement>(".plugin-external-list-tools");
      const status = document.querySelector<HTMLElement>(".plugin-external-status-row");
      const health = document.querySelector<HTMLElement>(".plugin-external-source-health");
      const selection = document.querySelector<HTMLElement>(".plugin-external-selection-row");
      const row = document.querySelector<HTMLElement>(".plugin-external-candidate-row");
      const candidateStatus = document.querySelector<HTMLElement>(".plugin-external-candidate-status");
      if (
        surface === null || tools === null || status === null || health === null ||
        selection === null || row === null || candidateStatus === null
      ) {
        throw new Error("Import dialog layout fixture is incomplete");
      }
      const toolsChildren = [...tools.children].map((child) => child.getBoundingClientRect());
      const healthBox = health.getBoundingClientRect();
      const selectionBox = selection.getBoundingClientRect();
      const rowBox = row.getBoundingClientRect();
      const statusBadgeBox = candidateStatus.getBoundingClientRect();
      return {
        width: surface.getBoundingClientRect().width,
        horizontalOverflow: surface.scrollWidth > surface.clientWidth + 1,
        toolsSameRow: new Set(toolsChildren.map((box) => box.top)).size === 1,
        statusSameRow: healthBox.top === selectionBox.top,
        candidateStatusSameRow: statusBadgeBox.top < rowBox.bottom &&
          statusBadgeBox.left > rowBox.left + rowBox.width * 0.65,
      };
    });
    expect(layout.width).toBeCloseTo(760, 0);
    expect(layout.horizontalOverflow).toBe(false);
    expect(layout.toolsSameRow).toBe(true);
    expect(layout.statusSameRow).toBe(true);
    expect(layout.candidateStatusSameRow).toBe(true);
  });

  // The header fact line states one line of package identity, so it has to read
  // as one line: every fact set at one size and sitting on one baseline. The
  // version was set a whole scale step above its neighbours, which no
  // `textContent` assertion can see and which no amount of baseline alignment
  // repairs — a line carrying two type sizes reads as two lines run together.
  it("sets every header fact at one size on one baseline", async () => {
    const page = await renderPage({
      viewport: { height: 900, width: 1440 },
      harnessStyles: `
        * { box-sizing: border-box; }
        html, body { margin: 0; }
        .plugin-detail-region { width: 900px; }
      `,
      markup: `
        <div class="plugin-detail-region"><article class="plugin-detail-pane">
          ${renderToStaticMarkup(createElement(Grid, { columns: "single", as: "header", className: "plugin-detail-header", dangerouslySetInnerHTML: { __html: `
            ${renderToStaticMarkup(createElement(Cluster, { align: "baseline", as: "p", className: "plugin-detail-facts", dangerouslySetInnerHTML: { __html: `<span>claude-code-provider</span><span class="plugin-version">v0.1.0</span><span>Built-in</span><span>Model services</span>` } }))}
          ` } }))}
        </article></div>
      `,
    });

    const facts = await page.evaluate(() => {
      const line = document.querySelector<HTMLElement>(".plugin-detail-facts");
      if (line === null) {
        throw new Error("Plugin detail header fixture is incomplete");
      }
      // The rendered glyphs, not the boxes around them: a fact whose own box is
      // taller still reads as aligned when its text sits where its neighbours'
      // text sits, and a fact wrapped in a nested container has no box a caller
      // could compare.
      const firstTextRect = (fact: Element) => {
        const walker = document.createTreeWalker(fact, NodeFilter.SHOW_TEXT);
        for (let node = walker.nextNode(); node !== null; node = walker.nextNode()) {
          if ((node.textContent ?? "").trim().length === 0) {
            continue;
          }
          const range = document.createRange();
          range.selectNodeContents(node);
          return {
            bottom: range.getBoundingClientRect().bottom,
            fontSize: getComputedStyle(node.parentElement as Element).fontSize,
          };
        }
        throw new Error("Plugin detail header fact carries no text");
      };
      return [...line.children].map((fact) => firstTextRect(fact));
    });

    expect(facts).toHaveLength(4);
    const [first] = facts;
    for (const fact of facts) {
      expect(fact.fontSize).toBe(first.fontSize);
      expect(fact.bottom).toBeCloseTo(first.bottom, 1);
    }
  });
});
