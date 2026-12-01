// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { ProductPage } from "@/shell/ProductPage";
import { WorkPageLayout, type WorkPageLabels } from "@/domains/personal/WorkPageLayout";
import { Grid } from "@/primitives/StyleUtilities";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { Button } from "@/primitives/Button";
import { SearchField } from "@/primitives/SearchField";
import { SettingsGroup, SettingsSectionFrame } from "@/primitives/settingsDisplay";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "./testUtils";

const SETTINGS_SCROLL_HARNESS = `
  * { box-sizing: border-box; }
  html, body { margin: 0; }
  .settings-scroll-host { display: flex; width: 100%; height: 700px; }
  .settings-scroll-tall { height: 1400px; }
`;

function settingsScrollFixture(embedded: boolean, phoneView: "list" | "detail"): string {
  const categories = [{ id: "general", label: "General" }, { id: "execution", label: "Execution" }, { id: "models", label: "Models" }, { id: "secrets", label: "Secrets" }, { id: "plugins", label: "Plugins" }, ...(embedded ? [] : [{ id: "permissions", label: "Permissions" }, { id: "diagnostics", label: "Runtime diagnostics" }])];
  const rail = createElement(SplitSurfacePane, { as: "aside", kind: "rail", flow: "grid", gap: "normal", className: "settings-rail", key: "rail" },
    createElement("div", { className: "settings-nav-search" }, createElement(SearchField, { ariaLabel: "Find settings", clearAriaLabel: "Clear search", id: "settings-nav-search", onChange: () => undefined, onClear: () => undefined, placeholder: "Search settings", value: "" })),
    createElement("div", { className: "settings-category-tabs", "aria-orientation": "vertical", role: "tablist" }, categories.map(({ id, label }, index) => createElement(Button, { "aria-controls": "settings-tabpanel", "aria-selected": index === 0, className: `settings-nav-item${index === 0 ? " is-active" : ""}`, id: `settings-tab-${id}`, key: id, role: "tab", tabIndex: index === 0 ? 0 : -1, variant: "row" }, createElement("div", { className: "settings-nav-copy" }, createElement("strong", null, label))))),
  );
  const panel = createElement(SplitSurfacePane, { as: "section", kind: "detail", flow: "grid", gap: "loose", className: "settings-panel", key: "panel" },
    createElement("header", { className: "settings-page-heading" }, createElement("h1", null, "General")),
    createElement("section", { "aria-labelledby": "settings-tab-general", id: "settings-tabpanel", role: "tabpanel", tabIndex: -1 }, createElement(SettingsSectionFrame, { children: createElement(SettingsGroup, { anchorId: "settings-group-profile", title: "Profile", children: [createElement("div", { className: "settings-scroll-tall", key: "detail" }, "A long settings document"), createElement(Button, { id: "settings-final-control", key: "last", variant: "secondary" }, "Final setting")] }) })),
  );
  const layout = { className: "settings-layout", "data-phone-view": phoneView };
  const settings = createElement(Grid, { columns: "single", className: "settings-shell" }, createElement(SplitSurface, layout, rail, panel));
  const labels: WorkPageLabels = { progress: "Progress", applications: "Applications", files: "Files", triggers: "Triggers", settings: "Settings" };
  const content = embedded
    ? createElement(WorkPageLayout, { destination: "settings", labels, navigationLabel: "Work pages", onNavigate: () => undefined, children: settings })
    : createElement(ProductPage, { children: settings });
  return renderToStaticMarkup(createElement("div", { className: "settings-scroll-host" }, content));
}

describe("Settings scroll ownership", () => {
  const renderPage = useStyledPage();

  it.each([
    { name: "wide Instance", width: 1440, embedded: false, columns: 2 },
    { name: "wide workspace", width: 1440, embedded: true, columns: 2 },
    { name: "tablet Instance", width: 1024, embedded: false, columns: 2 },
    { name: "tablet workspace", width: 1024, embedded: true, columns: 2 },
    { name: "compact Instance", width: 390, embedded: false, columns: 1 },
    { name: "compact workspace", width: 390, embedded: true, columns: 1 },
  ])("keeps $name large Settings reachable through the page's single wheel owner", async ({ width, embedded, columns }) => {
    const page = await renderPage({ harnessStyles: SETTINGS_SCROLL_HARNESS, markup: settingsScrollFixture(embedded, "detail"), viewport: { height: 900, width } });
    const geometry = await page.evaluate(() => {
      const owner = document.querySelector<HTMLElement>(".product-page")!;
      const layout = document.querySelector<HTMLElement>(".settings-layout")!;
      const rail = document.querySelector<HTMLElement>(".settings-rail")!;
      const panel = document.querySelector<HTMLElement>(".settings-panel")!;
      return {
        columns: getComputedStyle(layout).gridTemplateColumns.split(" ").length,
        ownerOverflow: getComputedStyle(owner).overflowY,
        ownerRange: owner.scrollHeight - owner.clientHeight,
        railBottom: rail.getBoundingClientRect().bottom,
        panelTop: panel.getBoundingClientRect().top,
        tabsVisible: document.querySelector<HTMLElement>(".settings-category-tabs")!.getBoundingClientRect().height > 0,
        descendants: [".product-page-canvas", ".settings-layout", ".settings-rail", ".settings-panel"].map(selector => {
          const node = document.querySelector<HTMLElement>(selector)!;
          return { selector, overflow: getComputedStyle(node).overflowY, range: node.scrollHeight - node.clientHeight };
        }),
      };
    });
    expect(geometry.columns).toBe(columns);
    expect(geometry.ownerOverflow).toBe("auto");
    expect(geometry.ownerRange).toBeGreaterThan(700);
    // Beside the document at width; on a phone a section is its own view and the list is another.
    expect(geometry.tabsVisible).toBe(columns === 2);
    if (columns === 1) expect(geometry.panelTop).toBeGreaterThanOrEqual(geometry.railBottom);
    for (const descendant of geometry.descendants) {
      expect(descendant.overflow, descendant.selector).toBe("visible");
      expect(descendant.range, descendant.selector).toBeLessThanOrEqual(1);
    }

    const panel = await page.locator(".settings-panel").boundingBox();
    if (panel === null) throw new Error("Settings panel has no pointer target");
    await page.mouse.move(panel.x + 40, 250);
    await page.mouse.wheel(0, 200);
    await page.waitForFunction(() => document.querySelector<HTMLElement>(".product-page")!.scrollTop > 0);
    const scrolled = await page.evaluate(() => ({
      owner: document.querySelector<HTMLElement>(".product-page")!.scrollTop,
      descendants: [".product-page-canvas", ".settings-layout", ".settings-rail", ".settings-panel"].map(selector => document.querySelector<HTMLElement>(selector)!.scrollTop),
      railTop: document.querySelector<HTMLElement>(".settings-rail")!.getBoundingClientRect().top,
      ownerTop: document.querySelector<HTMLElement>(".product-page")!.getBoundingClientRect().top,
    }));
    expect(scrolled.owner).toBeGreaterThan(0);
    expect(scrolled.descendants).toEqual([0, 0, 0, 0]);
    if (columns === 2) expect(Math.abs(scrolled.railTop - scrolled.ownerTop)).toBeLessThanOrEqual(1);

    await page.mouse.wheel(0, 4000);
    await page.waitForFunction(() => {
      const button = document.getElementById("settings-final-control")!.getBoundingClientRect();
      const owner = document.querySelector(".product-page")!.getBoundingClientRect();
      return button.top >= owner.top && button.bottom <= owner.bottom;
    });
    expect(await page.locator("#settings-final-control").evaluate(button => {
      const rect = button.getBoundingClientRect();
      const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
      return hit === button || button.contains(hit);
    })).toBe(true);
  });
});
