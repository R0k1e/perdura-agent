// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "@/styles/testUtils";
import { AppDialog } from "./AppDialog";

const LONG_BODY = Array.from({ length: 60 }, (_, index) => createElement("p", { key: index }, `Paragraph ${index} of a long document that has to scroll.`));
const PREVIEW = renderToStaticMarkup(createElement(AppDialog, { heightTier: "document", onClose: () => undefined, open: true, peek: true, title: "Notes.md", headerActions: createElement("a", { className: "btn btn--icon", href: "#" }, "D") }, ...LONG_BODY));

function inView(view: "centred" | "full"): string {
  return PREVIEW.replaceAll("centred", view);
}

async function measure(page: Awaited<ReturnType<ReturnType<typeof useStyledPage>>>) {
  return page.evaluate(() => {
    const surface = document.querySelector<HTMLElement>(".modal-surface")!.getBoundingClientRect();
    const head = document.querySelector<HTMLElement>(".dialog-head")!.getBoundingClientRect();
    const body = document.querySelector<HTMLElement>(".dialog-body")!;
    const first = body.firstElementChild!.getBoundingClientRect();
    const bodyBox = body.getBoundingClientRect();
    const style = getComputedStyle(body);
    return {
      surface: { left: surface.left, right: surface.right, top: surface.top, bottom: surface.bottom, width: surface.width },
      headBottom: head.bottom,
      bodyOverflowY: style.overflowY,
      insetTop: first.top - bodyBox.top,
      scrollable: body.scrollHeight > body.clientHeight,
      switchShown: getComputedStyle(document.querySelector(".dialog-view-switch")!).display !== "none",
      view: { width: window.innerWidth, height: window.innerHeight },
    };
  });
}

describe("document preview layout", () => {
  const renderPage = useStyledPage();

  it("keeps the header fixed, scrolls the body and ends with the inset it starts with", async () => {
    const page = await renderPage({ markup: inView("centred"), viewport: { height: 700, width: 1440 } });
    const before = await measure(page);
    expect(before.bodyOverflowY).toBe("auto");
    expect(before.scrollable).toBe(true);
    await page.evaluate(() => { const body = document.querySelector(".dialog-body")!; body.scrollTop = body.scrollHeight; });
    const after = await page.evaluate(() => {
      const body = document.querySelector<HTMLElement>(".dialog-body")!;
      const last = body.lastElementChild!.getBoundingClientRect();
      const box = body.getBoundingClientRect();
      return { bottomInset: box.bottom - last.bottom, headBottom: document.querySelector(".dialog-head")!.getBoundingClientRect().bottom };
    });
    expect(Math.abs(after.bottomInset - before.insetTop)).toBeLessThanOrEqual(1);
    expect(after.headBottom).toBe(before.headBottom);
  });

  it("fills the window in the full view", async () => {
    const page = await renderPage({ markup: inView("full"), viewport: { height: 800, width: 1440 } });
    const box = await measure(page);
    expect(box.surface).toMatchObject({ left: 0, right: 1440, top: 0, bottom: 800 });
  });

  it.each(["centred", "full"] as const)("fills the phone screen in the %s view without offering a choice", async (view) => {
    const page = await renderPage({ markup: inView(view), viewport: { height: 844, width: 390 } });
    const box = await measure(page);
    expect(box.surface).toMatchObject({ left: 0, right: 390, top: 0, bottom: 844 });
    expect(box.switchShown).toBe(false);
  });
});
