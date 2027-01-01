// @vitest-environment node
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { AvailabilityNotice } from "./ContextQueryView";
import { ProductPage } from "@/shell/ProductPage";
import { useStyledPage } from "@/styles/testUtils";
import { LayoutCard } from "@/primitives/DashboardLayout";
import { Grid, Text } from "@/primitives/StyleUtilities";
import { WorkPinButton } from "./WorkPageLayout";
import { Button } from "@/primitives/Button";

vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: null }) }));

describe("work directory card layout", () => {
  const renderPage = useStyledPage();
  it("gives every management-menu action the same normal, hover and disabled treatment", async () => {
    const page = await renderPage({ viewport: { width: 1440, height: 900 }, markup: renderToStaticMarkup(<div className="popover-surface workspace-directory-menu"><div className="personal-work-action-list"><WorkPinButton pinned={false} label="Pin" onToggle={() => {}} /><WorkPinButton pinned label="Unpin" onToggle={() => {}} /><Button role="menuitem" variant="row">Archive</Button><Button role="menuitem" variant="row" disabled>Unavailable management action</Button></div></div>) });
    const colors = await page.evaluate(() => {
      const probe = document.createElement("span"); document.body.append(probe);
      const color = (token: string) => { probe.style.color = `var(${token})`; return getComputedStyle(probe).color; };
      const palette = { ink: color("--text-primary"), accent: color("--accent"), muted: color("--text-tertiary") }; probe.remove(); return palette;
    });
    for (const label of ["Pin", "Unpin", "Archive"]) {
      await page.mouse.move(1000, 800);
      const action = page.getByRole("menuitem", { name: label, exact: true });
      await expect.poll(() => action.evaluate((element) => getComputedStyle(element).color)).toBe(colors.ink);
      await action.hover(); await expect.poll(() => action.evaluate((element) => getComputedStyle(element).color)).toBe(colors.accent);
      await page.mouse.down(); expect(await action.evaluate((element) => getComputedStyle(element).color)).toBe(colors.accent); await page.mouse.up();
    }
    const disabled = page.getByRole("menuitem", { name: "Unavailable management action", exact: true });
    expect(await disabled.evaluate((element) => getComputedStyle(element).color)).toBe(colors.muted);
    expect(await disabled.evaluate((element) => parseFloat(getComputedStyle(element).opacity))).toBeLessThan(1);
    await page.keyboard.press("Tab"); const pin = page.getByRole("menuitem", { name: "Pin", exact: true }); await pin.focus();
    expect(await pin.evaluate((element) => parseFloat(getComputedStyle(element).outlineWidth))).toBeGreaterThan(0);
  });
  it("keeps explicit work actions accented across interaction states and disabled actions muted", async () => {
    const page = await renderPage({ viewport: { width: 1440, height: 900 }, markup: renderToStaticMarkup(<><LayoutCard recordId="work" title="Research" description={null} status="Waiting" onOpen={() => {}} openLabel="Open work" actions={null} statistics={null} /><Button variant="link" disabled>Unavailable action</Button></>) });
    const colors = await page.evaluate(() => {
      const probe = document.createElement("span"); document.body.append(probe);
      probe.style.color = "var(--accent)"; const accent = getComputedStyle(probe).color;
      probe.style.color = "var(--text-tertiary)"; const muted = getComputedStyle(probe).color; probe.remove();
      return { accent, muted };
    });
    const action = page.getByRole("button", { name: "Open work Research", exact: true });
    const color = () => action.evaluate((element) => getComputedStyle(element).color);
    expect(await color()).toBe(colors.accent);
    await action.hover(); expect(await color()).toBe(colors.accent);
    await page.mouse.down(); expect(await color()).toBe(colors.accent); await page.mouse.up();
    expect(await page.getByRole("button", { name: "Unavailable action", exact: true }).evaluate((element) => getComputedStyle(element).color)).toBe(colors.muted);
    await page.keyboard.press("Tab"); await action.focus();
    expect(await action.evaluate((element) => parseFloat(getComputedStyle(element).outlineWidth))).toBeGreaterThan(0);
  });
  it.each([1440, 1024, 768, 390])("keeps directory rows coherent while sizing sparse cards to their contents at %ipx", async (width) => {
    const title = "A very long work title with detailed research requirements ".repeat(20);
    const card = (contextId: string, name: string) => <LayoutCard recordId={contextId} title={name} description={contextId === "long" ? "A detailed goal with original evidence. ".repeat(40) : contextId === "short" ? "Short goal" : null} preview={contextId === "long" ? <Text tone="normal" truncate className="personal-work-preview">Recorded result title</Text> : null} status={contextId === "long" ? "已归档" : "Cancelling"} onOpen={() => {}} openLabel="Open work" actions={null} statistics={null} />;
    const page = await renderPage({ viewport: { width, height: 900 }, markup: renderToStaticMarkup(<ProductPage><Grid columns="implicit" gap="loose" className="personal-work-directory">{card("long", title)}{card("short", "Short work")}{card("empty", "No goal")}</Grid></ProductPage>) });
    const titleHeading = page.getByRole("heading", { name: title, exact: true });
    const metrics = await page.evaluate(() => {
      const cards = [...document.querySelectorAll<HTMLElement>(".personal-work-card")];
      const heading = cards[0]?.querySelector<HTMLElement>("h2");
      const shortHeading = cards[1]?.querySelector<HTMLElement>("h2");
      const status = cards[0]?.querySelector<HTMLElement>(".personal-work-card-title > span");
      if (!heading || !shortHeading || !status) throw new Error("Directory cards did not render");
      return { titleHeight: heading.clientHeight, titleLineHeight: parseFloat(getComputedStyle(heading).lineHeight), heights: cards.map((card) => card.clientHeight), footerOffsets: cards.map((card) => card.querySelector("footer")!.getBoundingClientRect().top - card.getBoundingClientRect().top), goalHeight: cards[0].querySelector<HTMLElement>(".personal-work-card-goal")!.clientHeight, goalLineHeight: parseFloat(getComputedStyle(cards[0].querySelector(".personal-work-card-goal")!).lineHeight), overflow: document.documentElement.scrollWidth > innerWidth, statusHeight: status.clientHeight, statusLineHeight: parseFloat(getComputedStyle(status).fontSize) * 1.5 };
    });
    expect(metrics.titleHeight).toBeLessThanOrEqual(metrics.titleLineHeight * 2 + 1);
    if (width > 980) {
      expect(metrics.heights[0]).toBe(metrics.heights[1]);
      expect(metrics.footerOffsets[0]).toBe(metrics.footerOffsets[1]);
    } else {
      expect(metrics.heights[0]).toBeGreaterThan(metrics.heights[1]);
    }
    expect(metrics.heights[1]).toBeGreaterThan(metrics.heights[2]);
    expect(metrics.goalHeight).toBeLessThanOrEqual(metrics.goalLineHeight * 2 + 1);
    expect(metrics.overflow).toBe(false);
    expect(metrics.statusHeight).toBeLessThanOrEqual(metrics.statusLineHeight + 1);
    await expect(titleHeading.getAttribute("data-tooltip-truncated")).resolves.toBe("");
    await expect(titleHeading.textContent()).resolves.toBe(title);
  });
  it.each([1440, 900, 390])("keeps the title visible and the longest status inside its card at %ipx", async (width) => {
    const status = "Waiting for the model provider · 3 attempts failed · next attempt in 12 minutes";
    const card = (id: string, stated: string) => <LayoutCard recordId={id} title="Compare the measurements" status={<span role="status">{stated}</span>} onOpen={() => {}} openLabel="Open work" />;
    const page = await renderPage({ viewport: { width, height: 900 }, markup: renderToStaticMarkup(<ProductPage><Grid columns="implicit" gap="loose" className="personal-work-directory">{card("long", status)}{card("short", "Idle")}{card("third", "Idle")}</Grid></ProductPage>) });
    const boxes = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>(".personal-work-card")].map((element) => {
      const heading = element.querySelector<HTMLElement>("h2")!; const stated = element.querySelector<HTMLElement>("[role=status]")!;
      const text = document.createRange(); text.selectNodeContents(heading);
      return { edge: element.getBoundingClientRect().right, title: heading.getBoundingClientRect().toJSON() as DOMRect, titleText: text.getBoundingClientRect().width, status: stated.getBoundingClientRect().toJSON() as DOMRect };
    }));
    for (const box of boxes) {
      expect(box.titleText).toBeGreaterThan(0);
      expect(box.title.width).toBeGreaterThanOrEqual(box.titleText);
      expect(box.status.right).toBeLessThanOrEqual(box.edge);
    }
    expect(boxes[0].status.top).toBeGreaterThanOrEqual(boxes[0].title.bottom);
    expect(boxes[1].status.top).toBeLessThan(boxes[1].title.bottom);
  });
  it.each([1440, 390])("keeps expanded unavailable-source diagnostics inside the page at %ipx", async (width) => {
    const source = { waits_only_for_reply: false, context_id: "opaque-owner", parent_context_id: null, layer: "workspace" as const, title: "Research sources", goal: null, lifecycle: null, revision: null, availability: "unavailable" as const, unavailable_reason: "Detailed diagnostic evidence ".repeat(40) };
    const page = await renderPage({ viewport: { width, height: 900 }, markup: renderToStaticMarkup(<QueryClientProvider client={new QueryClient()}><ProductPage><AvailabilityNotice connectionId="remote" sources={[source]} /></ProductPage></QueryClientProvider>) });
    const disclosure = page.locator(".availability-notice details");
    expect(await disclosure.getAttribute("open")).toBeNull();
    await disclosure.locator("summary").click();
    expect(await disclosure.getAttribute("open")).toBe("");
    expect(await disclosure.locator("code").textContent()).toContain(source.unavailable_reason);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expect.poll(() => disclosure.locator("pre").evaluate(element => element.scrollWidth > element.clientWidth)).toBe(false);
  });

});
