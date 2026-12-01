// @vitest-environment node
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { WorkPageLayout } from "@/domains/personal/WorkPageLayout";
import { PageHead } from "@/shell/PageHead";
import { TextField } from "@/primitives/TextField";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "./testUtils";

describe("Dashboard compact acceptance geometry", () => {
  const render = useStyledPage();
  // The editor decides its levels from the width of its own area, so a wide
  // window whose area is narrowed beside the side panels shows one level too.
  async function renderModels(width: number, area: string, detailOpen: boolean) {
    const markup = renderToStaticMarkup(createElement("main", null,
      createElement("div", { className: "settings-model-registry-surface", style: { width: area } },
        createElement(SplitSurface, { className: "settings-model-editor", compactMode: "master-detail", detailOpen },
          createElement(SplitSurfacePane, { as: "aside", className: "settings-model-list-rail", kind: "rail" }, "Model"),
          createElement(SplitSurfacePane, { className: "settings-model-detail", kind: "detail" },
            createElement(TextField, { label: "Model", value: "model", onChange: () => undefined }),
            createElement("button", { type: "button" }, "Save"),
          ),
        ),
      ),
    ));
    const page = await render({ viewport: { width, height: 844 }, markup });
    return {
      list: await page.locator(".settings-model-list-rail").boundingBox(),
      form: await page.locator(".settings-model-detail").boundingBox(),
      save: await page.locator("button").boundingBox(),
    };
  }

  it("keeps the Models list and detail side by side when their area fits both", async () => {
    const { list, form, save } = await renderModels(1440, "900px", false);
    if (list === null || form === null || save === null) throw new Error("Missing Models pane");
    expect(form.width).toBeGreaterThan(200);
    expect(form.x).toBeGreaterThanOrEqual(list.x + list.width);
  });

  it.each([[390, "100%"], [1440, "560px"]] as const)("shows one Models level at a time at %spx in a %s area", async (width, area) => {
    const onList = await renderModels(width, area, false);
    expect(onList.list).not.toBeNull();
    expect(onList.form).toBeNull();
    const onDetail = await renderModels(width, area, true);
    if (onDetail.form === null || onDetail.save === null) throw new Error("Missing Models detail");
    expect(onDetail.list).toBeNull();
    expect(onDetail.form.width).toBeGreaterThan(200);
    expect(onDetail.save.x + onDetail.save.width).toBeLessThanOrEqual(width);
  });
  it("wraps the complete compact goal and keeps navigation reachable through the page scroller", async () => {
    const goal = "A long goal with a path /workspace/results/report.md. ".repeat(30);
    const head = createElement(PageHead, { title: "Research", status: null, children: createElement("div", { className: "personal-progress-goal" }, createElement("div", { className: "personal-inline-metadata" }, createElement("p", null, goal))) });
    const markup = renderToStaticMarkup(createElement(WorkPageLayout, { destination: "progress", head, labels: { progress: "Progress", files: "Files", triggers: "Triggers", applications: "Applications", settings: "Settings" }, navigationLabel: "Work pages", onNavigate: () => undefined, children: createElement("p", null, "Workspace progress") }));
    const page = await render({ viewport: { width: 390, height: 844 }, markup: `<main style="height:100vh;display:flex;flex-direction:column">${markup}</main>` });
    const paragraph = page.locator(".personal-inline-metadata > p");
    expect(await paragraph.textContent()).toBe(goal);
    const geometry = await paragraph.evaluate((node) => ({ height: node.getBoundingClientRect().height, line: Number.parseFloat(getComputedStyle(node).lineHeight), clientHeight: node.clientHeight, scrollHeight: node.scrollHeight, clientWidth: node.clientWidth, scrollWidth: node.scrollWidth }));
    expect(geometry.height).toBeGreaterThan(geometry.line * 3);
    expect(geometry.scrollHeight).toBeLessThanOrEqual(geometry.clientHeight + 1);
    expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
    const navigation = page.getByRole("navigation", { name: "Work pages" });
    // Scrolled until its bottom edge meets the scroller's, whatever the font
    // metrics put above it. A scroll offset is a whole pixel, so the aligned
    // edge may stay up to one pixel past; a page that overflows the window
    // leaves it further out.
    const reachable = await navigation.evaluate((node) => {
      node.scrollIntoView({ block: "end" });
      const bounds = node.getBoundingClientRect();
      const scroller = node.closest(".product-page")!;
      return { top: bounds.top, bottom: bounds.bottom, scrollTop: scroller.scrollTop, clientWidth: scroller.clientWidth, scrollWidth: scroller.scrollWidth };
    });
    expect(reachable.scrollTop).toBeGreaterThan(0);
    expect(reachable.top).toBeGreaterThanOrEqual(0);
    expect(reachable.bottom).toBeLessThan(844 + 1);
    expect(reachable.scrollWidth).toBeLessThanOrEqual(reachable.clientWidth + 1);
  });
});
