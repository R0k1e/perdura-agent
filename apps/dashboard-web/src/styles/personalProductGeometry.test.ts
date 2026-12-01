// @vitest-environment node
import { Fragment, createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { PersonalWorkspaceFrame } from "@/shell/PersonalWorkspaceFrame";
import { LocationPath, WorkPageLayout, type WorkPageLabels, type LocationCrumb } from "@/domains/personal/WorkPageLayout";
import { PageHead } from "@/shell/PageHead";
import { Button } from "@/primitives/Button";
import { ProductPage, ProductSection } from "@/shell/ProductPage";
import { PersonalSidebar } from "@/domains/personal/PersonalSidebar";
import { FileBrowser } from "@/domains/files/FileBrowser";
import { useStyledPage } from "./testUtils";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { SidebarGroupLabel } from "@/shell/SidebarRow";
const labels: WorkPageLabels = { progress: "Progress", applications: "Applications", files: "Files", triggers: "Triggers", settings: "Settings" };
// The chat column docked beside the page, or the toggle that opens it.
const chatPanel = createElement("aside", { className: "agent-panel" }, createElement("section", { className: "personal-agent-window" }, "Conversation"));
const chatToggle = createElement("div", { className: "agent-panel-toggle-slot" }, createElement(Button, { className: "agent-panel-toggle", variant: "icon", "aria-label": "Chat" }, "C"));
const closedChat = { chatToggle, panel: null, panelWidth: 390, inlineConversation: false };
function markup(chatOpen = false, crumbs: readonly LocationCrumb[] = [{ label: "Work", onOpen: () => undefined }]) {
  return renderToStaticMarkup(createElement(PersonalWorkspaceFrame, { navigationRevision: 0, ...closedChat, chatToggle: chatOpen ? null : chatToggle, panel: chatOpen ? chatPanel : null, sidebar: () => createElement("nav", null, "Home · Work"), title: createElement(LocationPath, { crumbs }), children: createElement(WorkPageLayout, { destination: "progress", head: createElement(PageHead, { title: "A long work title ".repeat(12), status: { tone: "active", word: "Running", reason: "Survey and plan · running 3m 2s" }, meta: ["Release notes writer", "gpt-6.1"] }), labels, navigationLabel: "Work pages", onNavigate: () => undefined, children: createElement(ProductSection, { title: "Plan", children: Array.from({ length: 80 }, (_, index) => createElement("p", { key: index }, `Work item ${index}`)) }) }) }));
}
describe("personal product container ownership", () => {
  const renderPage = useStyledPage();
  it.each([720, 390, 1440])("keeps workspace heading labels clear of full-size actions at %spx", async (width) => {
    const headers = ["WORKSPACES", "Long workspace navigation heading", "工作区与长期项目导航"].map(label => createElement("section", { className: "personal-sidebar-pins", key: label }, createElement(SidebarGroupLabel, {
      secondaryAction: createElement("span", { className: "personal-workspace-heading-actions" }, createElement(Button, { variant: "icon", "aria-label": "Create workspace" }, "+"), createElement(Button, { variant: "icon", "aria-label": "Workspace menu" }, "…")),
    }, label)));
    const page = await renderPage({ markup: renderToStaticMarkup(createElement("div", { className: "personal-sidebar", style: { width: width === 720 ? 168 : 208 } }, headers)), viewport: { width, height: 900 } });
    const rows = await page.locator(".sidebar-group-label").evaluateAll(elements => elements.map(element => {
      const label = element.querySelector(".sidebar-group-label-text")!.getBoundingClientRect();
      const actions = element.querySelector(".personal-workspace-heading-actions")!.getBoundingClientRect();
      return { separate: label.right <= actions.left || label.bottom <= actions.top, labelHeight: label.height, labelFont: parseFloat(getComputedStyle(element).fontSize), buttons: [...element.querySelectorAll("button")].map(button => ({ width: button.getBoundingClientRect().width, height: button.getBoundingClientRect().height })), overflow: element.scrollWidth > element.clientWidth };
    }));
    expect(rows.every(row => row.separate && !row.overflow)).toBe(true);
    expect(rows[0]!.labelHeight).toBeLessThanOrEqual(rows[0]!.labelFont * 1.8);
    expect(rows.flatMap(row => row.buttons).every(button => button.width >= 24 && button.height >= 24)).toBe(true);
  });
  it.each([1440, 768, 390])("keeps one page scroll owner and reachable navigation at %spx", async (width) => {
    const page = await renderPage({ markup: markup(), viewport: { width, height: 900 } });
    const geometry = await page.evaluate(() => {
      const shell = document.querySelector<HTMLElement>(".personal-product-shell")!;
      const main = document.querySelector<HTMLElement>(".personal-product-main")!;
      const content = document.querySelector<HTMLElement>(".personal-product-content")!;
      const page = document.querySelector<HTMLElement>(".product-page")!;
      const canvas = document.querySelector<HTMLElement>(".product-page-canvas")!;
      const nav = document.querySelector<HTMLElement>(".personal-work-navigation")!;
      const sidebar = document.querySelector<HTMLElement>(".personal-product-sidebar")!;
      const toggle = document.querySelector<HTMLElement>(".personal-product-navigation-toggle")!;
      return { sidebarVisibility: getComputedStyle(sidebar).visibility, navigationReachable: toggle.getBoundingClientRect().width > 0 && toggle.getBoundingClientRect().height > 0, shellWidth: shell.clientWidth, viewportWidth: innerWidth, mainRight: main.getBoundingClientRect().right, contentRight: content.getBoundingClientRect().right, contentOverflow: getComputedStyle(content).overflowY, pageOverflow: getComputedStyle(page).overflowY, pageScroll: page.scrollHeight > page.clientHeight, canvasOverflow: getComputedStyle(canvas).overflowY, pageWidth: page.clientWidth, pageScrollWidth: page.scrollWidth, canvasWidth: canvas.getBoundingClientRect().width, navWidth: nav.getBoundingClientRect().width, h1s: shell.querySelectorAll("h1").length };
    });
    expect(geometry.shellWidth).toBe(geometry.viewportWidth);
    expect(geometry.sidebarVisibility).toBe(width === 390 ? "hidden" : "visible");
    expect(geometry.navigationReachable).toBe(width === 390);
    expect(geometry.mainRight).toBeLessThanOrEqual(geometry.viewportWidth + 1);
    expect(geometry.contentRight).toBeLessThanOrEqual(geometry.viewportWidth + 1);
    expect(geometry.pageScrollWidth).toBeLessThanOrEqual(geometry.pageWidth + 1);
    expect(geometry.contentOverflow).toBe("hidden");
    expect(geometry.pageOverflow).toBe("auto");
    expect(geometry.pageScroll).toBe(true);
    expect(geometry.canvasOverflow).toBe("visible");
    expect(geometry.h1s).toBe(1);
    expect(geometry.navWidth).toBeLessThanOrEqual(geometry.canvasWidth + 1);
    expect(await page.locator(".personal-work-primary-tabs button").allTextContents()).toEqual([labels.progress, labels.applications, labels.triggers]);
    expect(await page.locator(".personal-work-secondary-tabs > button").allTextContents()).toEqual([labels.files, labels.settings]);
  });
});

describe("long evidence location paths", () => {
  const renderPage = useStyledPage();
  it.each([1440, 768])("retains the directory crumb and bounds long Context and execution labels at %spx", async (width) => {
    const crumbs = ["Work", "A long Context title ".repeat(30), "Prepare the observed JSON report"].map((label) => ({ label, onOpen: () => undefined }));
    const page = await renderPage({ markup: markup(false, crumbs), viewport: { width, height: 900 } });
    const geometry = await page.evaluate(() => {
      const path = document.querySelector<HTMLElement>(".personal-location-path")!;
      const labels = [...path.querySelectorAll<HTMLElement>(".personal-location-crumb")];
      const bounds = path.getBoundingClientRect();
      return { directoryWidth: labels[0]!.clientWidth, directoryScrollWidth: labels[0]!.scrollWidth, bounds: labels.map((label) => ({ left: label.getBoundingClientRect().left, right: label.getBoundingClientRect().right })), pathLeft: bounds.left, pathRight: bounds.right };
    });
    expect(geometry.directoryScrollWidth).toBeLessThanOrEqual(geometry.directoryWidth);
    expect(geometry.bounds.every((label) => label.left >= geometry.pathLeft && label.right <= geometry.pathRight + 1)).toBe(true);
    expect(await page.locator(".personal-location-crumb").allTextContents()).toEqual(crumbs.map((crumb) => crumb.label));
  });
});

describe("conversation space allocation", () => {
  const renderPage = useStyledPage();
  it.each([1440, 768, 390])("docks the chat beside the same work body and gives its width back on close at %spx", async (width) => {
    const page = await renderPage({ markup: markup(true), viewport: { width, height: 900 } });
    const geometry = await page.evaluate(() => {
      const sidebar = document.querySelector<HTMLElement>(".personal-product-sidebar")!;
      const toggle = document.querySelector<HTMLElement>(".personal-product-navigation-toggle")!;
      const main = document.querySelector<HTMLElement>(".personal-product-main")!.getBoundingClientRect();
      const panel = document.querySelector<HTMLElement>(".workspace-aside")!.getBoundingClientRect();
      return { main: { left: main.left, right: main.right, width: main.width }, panel: { left: panel.left, right: panel.right, width: panel.width, top: panel.top, bottom: panel.bottom }, sidebarVisibility: getComputedStyle(sidebar).visibility, navigationReachable: toggle.getBoundingClientRect().width > 0, viewportWidth: innerWidth, viewportHeight: innerHeight, scrollWidth: document.documentElement.scrollWidth };
    });
    expect(geometry.sidebarVisibility).toBe(width <= 700 ? "hidden" : "visible");
    expect(geometry.navigationReachable).toBe(width <= 700);
    expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.viewportWidth);
    if (width <= 700) {
      // A narrow screen keeps the page whole and shows the chat as a sheet from the bottom.
      expect(geometry.main.width).toBe(width);
      expect(geometry.panel).toMatchObject({ left: 0, right: width, bottom: geometry.viewportHeight });
      expect(geometry.panel.top).toBeGreaterThan(0);
    } else {
      // A wide screen insets the column by one gutter from the page and from the window's edges.
      const gutter = geometry.panel.left - geometry.main.right;
      expect(gutter).toBeGreaterThan(0);
      expect(width - geometry.panel.right).toBeCloseTo(gutter, 0);
      expect(geometry.panel.top).toBeCloseTo(gutter, 0);
      expect(geometry.viewportHeight - geometry.panel.bottom).toBeCloseTo(gutter, 0);
      expect(geometry.panel.width).toBeGreaterThanOrEqual(320);
    }
    const selectedBody = await page.locator(".personal-product-content").elementHandle();
    await page.evaluate(() => {
      document.querySelector(".agent-panel")!.remove();
    });
    expect(await selectedBody?.evaluate((body) => body === document.querySelector(".personal-product-content"))).toBe(true);
    const closedMain = await page.locator(".personal-product-main").boundingBox();
    const outerGutter = width - geometry.panel.right;
    expect(closedMain?.width).toBeCloseTo(width - geometry.main.left - outerGutter, 0);
    expect(await page.getByText("Work item 42", { exact: true }).count()).toBe(1);
  });
});

describe("chat column and toggle clearance", () => {
  const renderPage = useStyledPage();
  it.each(["Research workspace", "Supplier cost and delivery comparison ".repeat(30)])("bounds the recipient caption while retaining its full accessible text at a short viewport", async (recipient) => {
    const caption = `Send message to ${recipient}`;
    const markup = renderToStaticMarkup(createElement("aside", { className: "agent-panel" }, createElement("section", { className: "personal-agent-window" }, createElement("p", { className: "channel-composer-recipient", title: caption }, caption))));
    const page = await renderPage({ markup, viewport: { width: 720, height: 450 } });
    const label = page.locator(".channel-composer-recipient");
    const geometry = await label.evaluate(node => {
      const style = getComputedStyle(node);
      return { height: node.getBoundingClientRect().height, line: parseFloat(style.lineHeight), padding: parseFloat(style.paddingTop) + parseFloat(style.paddingBottom) };
    });
    expect(geometry.height).toBeLessThanOrEqual(geometry.line * 2 + geometry.padding + 1);
    expect(await label.textContent()).toBe(caption);
    expect(await label.getAttribute("title")).toBe(caption);
  });

  it.each([1440, 1024, 390, 720])("keeps the last file selectable in the full height browser at %spx", async (width) => {
    const height = width === 720 ? 450 : 844;
    const browser = createElement(FileBrowser, {
      currentDirectory: "", selected: null, onSelect: () => undefined, onOpenDirectory: () => undefined,
      levelsByDir: { "": { nodes: Array.from({ length: 40 }, (_, index) => ({ kind: "file" as const, name: `report-${index}.md`, path: `report-${index}.md`, size: 100 })), isLoading: false, isError: false, failure: null } },
    });
    const frame = renderToStaticMarkup(createElement(PersonalWorkspaceFrame, {
      navigationRevision: 0, ...closedChat, sidebar: () => "Navigation", title: null,
      children: createElement(WorkPageLayout, { destination: "files", head: createElement("div", { className: "personal-work-head" }, createElement(PageHead, { title: "Research files", status: { tone: "active", word: "Running" } })), labels, navigationLabel: "Work pages", onNavigate: () => undefined, children: createElement("div", { className: "context-files" }, browser) }),
    }));
    const page = await renderPage({ markup: frame, viewport: { width, height } });
    const last = page.locator(".files-browser-row").last();
    await last.evaluate(node => node.addEventListener("click", () => document.body.dataset.selected = "true"));
    await last.scrollIntoViewIfNeeded();
    await last.click();
    expect(await page.locator("body").getAttribute("data-selected")).toBe("true");
    const bounds = await last.boundingBox();
    const launcher = await page.locator(".agent-panel-toggle").boundingBox();
    if (bounds === null || launcher === null) throw new Error("Missing file or chat toggle");
    const overlaps = bounds.x < launcher.x + launcher.width && bounds.x + bounds.width > launcher.x && bounds.y < launcher.y + launcher.height && bounds.y + bounds.height > launcher.y;
    expect(overlaps).toBe(false);
    expect(await page.locator(".files-browser-row").count()).toBe(40);
    if (height === 450) {
      const scroll = await page.evaluate(() => {
        const page = document.querySelector(".product-page")!;
        const header = document.querySelector(".personal-work-head")!;
        const browser = document.querySelector(".files-browser")!;
        return { pageTop: page.scrollTop, headerBottom: header.getBoundingClientRect().bottom, viewportTop: page.getBoundingClientRect().top, innerHeight: browser.clientHeight, innerScrollHeight: browser.scrollHeight };
      });
      expect(scroll.pageTop).toBeGreaterThan(0);
      expect(scroll.headerBottom).toBeLessThan(scroll.viewportTop);
      expect(scroll.innerScrollHeight).toBeLessThanOrEqual(scroll.innerHeight + 1);
    }
  });

  it.each([1440, 1024, 390])("uses the full work height while keeping the last action clickable at %spx", async (width) => {
    const frame = renderToStaticMarkup(createElement(PersonalWorkspaceFrame, {
      navigationRevision: 0, ...closedChat, sidebar: () => "Navigation", title: null,
      children: createElement(ProductPage, null,
        ...Array.from({ length: 60 }, (_, index) => createElement("p", { key: index }, `Recorded item ${index}`)),
        createElement(Button, { id: "last-action", variant: "primary" }, "Open final result")),
    }));
    const page = await renderPage({ markup: frame, viewport: { width, height: 844 } });
    // The work fills the page surface down to its inner edge: the window's bottom on a phone, the card's border on a wide screen.
    const { bottom, surfaceInnerBottom } = await page.evaluate(() => {
      const main = document.querySelector<HTMLElement>(".personal-product-main")!;
      return { bottom: document.querySelector(".personal-product-content")!.getBoundingClientRect().bottom, surfaceInnerBottom: main.getBoundingClientRect().bottom - parseFloat(getComputedStyle(main).borderBottomWidth) };
    });
    expect(bottom).toBe(surfaceInnerBottom);
    expect(surfaceInnerBottom).toBeGreaterThan(844 - 24);
    await page.evaluate(() => document.querySelector("#last-action")!.addEventListener("click", () => document.body.dataset.opened = "true"));
    const action = page.locator("#last-action");
    await action.scrollIntoViewIfNeeded();
    await action.click();
    expect(await page.locator("body").getAttribute("data-opened")).toBe("true");
    await action.focus();
    await page.keyboard.press("Enter");
    expect(await action.evaluate(node => node === document.activeElement)).toBe(true);
    const actionBox = await action.boundingBox();
    const launcherBox = await page.locator(".agent-panel-toggle").boundingBox();
    if (actionBox === null || launcherBox === null) throw new Error("Missing action or chat toggle");
    const overlaps = actionBox.x < launcherBox.x + launcherBox.width && actionBox.x + actionBox.width > launcherBox.x && actionBox.y < launcherBox.y + launcherBox.height && actionBox.y + actionBox.height > launcherBox.y;
    expect(overlaps).toBe(false);
  });
});

describe("navigation drawer and space card", () => {
  const renderPage = useStyledPage();
  it.each([
    [700, false, true], [701, false, false], [900, true, false], [901, true, false],
  ] as const)("decides the drawer by the viewport alone at %spx with the chat open %s", async (width, chatOpen, drawer) => {
    const page = await renderPage({ markup: markup(chatOpen), viewport: { width, height: 900 } });
    const position = await page.evaluate(() => getComputedStyle(document.querySelector(".personal-product-sidebar")!).position);
    expect(position === "fixed").toBe(drawer);
  });

  it.each([1440, 390])("gives a long marked sidebar label its own space at %spx", async (width) => {
    const sidebar = createElement(PersonalSidebar, {
      brand: "Perdura", brandAction: null, active: "home", activeTarget: null,
      labels: { search: "Search", home: "Conversation updates across all workspaces ".repeat(10), work: "Work", settings: "Settings" },
      pinnedLabel: "Pinned", pins: [], onNavigate: () => undefined, onOpenWork: () => undefined, footer: null,
      marks: { home: true, results: true, apps: true },
    });
    const page = await renderPage({ markup: renderToStaticMarkup(createElement("div", { style: { width: width === 390 ? 280 : 208 } }, sidebar)), viewport: { width, height: 844 } });
    const labels = await page.locator(".personal-navigation-label:has(.unread-dot)").evaluateAll(elements => elements.map(element => {
      const name = element.querySelector<HTMLElement>("span")!;
      const dot = element.querySelector(".unread-dot")!.getBoundingClientRect();
      return { gap: dot.left - name.getBoundingClientRect().right, dotWidth: dot.width, ellipsis: getComputedStyle(name).textOverflow, clipped: name.scrollWidth > name.clientWidth };
    }));
    expect(labels).toHaveLength(3);
    expect(labels[0]).toMatchObject({ clipped: true, ellipsis: "ellipsis" });
    expect(labels.every(({ gap, dotWidth }) => gap > 0 && dotWidth > 0)).toBe(true);
  });

  it.each([1440, 768])("keeps the space card as the sidebar's last element at its foot at %spx", async (width) => {
    const sidebar = createElement(PersonalSidebar, { brand: "Perdura", brandAction: null, active: "home", activeTarget: null, labels: { search: "Search", home: "Home", work: "Work", settings: "Settings" }, pinnedLabel: "Pinned", pins: [], onNavigate: () => undefined, onOpenWork: () => undefined, footer: createElement("div", { className: "personal-space" }, createElement(Button, { className: "personal-space-trigger", variant: "row" }, "Personal space")) });
    const frame = renderToStaticMarkup(createElement(PersonalWorkspaceFrame, { navigationRevision: 0, ...closedChat, chatToggle: null, sidebar: () => sidebar, title: "Home", children: createElement(ProductPage, null, "Home") }));
    const page = await renderPage({ markup: frame, viewport: { width, height: 900 } });
    const geometry = await page.evaluate(() => {
      const sidebar = document.querySelector<HTMLElement>(".personal-sidebar")!;
      const card = document.querySelector<HTMLElement>(".personal-space")!;
      const last = [...sidebar.querySelectorAll<HTMLElement>("*")].filter((node) => node.getBoundingClientRect().height > 0).at(-1)!;
      return { last: card.contains(last), gap: sidebar.getBoundingClientRect().bottom - card.getBoundingClientRect().bottom, cardTop: card.getBoundingClientRect().top };
    });
    expect(geometry.last).toBe(true);
    expect(geometry.gap).toBeLessThanOrEqual(40);
    expect(geometry.cardTop).toBeGreaterThan(450);
  });

  it.each([1440, 768])("spans the Workspaces heading and its create control across a nav row with the row's label inset at %spx", async (width) => {
    const sidebar = createElement(PersonalSidebar, { brand: "Perdura", brandAction: null, active: "home", activeTarget: null, labels: { search: "Search", home: "Home", work: "Work", settings: "Settings" }, pinnedLabel: "Pinned", pins: [], onNavigate: () => undefined, onOpenWork: () => undefined, onCreateWork: () => undefined, connectionId: "local", entries: [], footer: null });
    const frame = renderToStaticMarkup(createElement(PersonalWorkspaceFrame, { navigationRevision: 0, ...closedChat, chatToggle: null, sidebar: () => sidebar, title: "Home", children: createElement(ProductPage, null, "Home") }));
    const page = await renderPage({ markup: frame, viewport: { width, height: 900 } });
    const geometry = await page.evaluate(() => {
      const box = (selector: string) => document.querySelector<HTMLElement>(selector)!.getBoundingClientRect();
      const row = box(".personal-sidebar-navigation .sidebar-row-shell .sidebar-row");
      const rowLabel = box(".personal-sidebar-navigation .sidebar-row-shell .sidebar-row-marker");
      const heading = box(".personal-workspace-overview");
      const headingLabel = box(".personal-workspace-overview > span");
      const create = box(".personal-workspace-create");
      return { left: heading.left - row.left, right: create.right - row.right, inset: (headingLabel.left - heading.left) - (rowLabel.left - row.left) };
    });
    expect(geometry).toEqual({ left: 0, right: 0, inset: 0 });
  });

  it.each([
    [Locale.EN, 390], [Locale.EN, 768], [Locale.EN, 1024], [Locale.EN, 1440],
    [Locale.ZH_CN, 390], [Locale.ZH_CN, 768], [Locale.ZH_CN, 1024], [Locale.ZH_CN, 1440],
  ] as const)("keeps section labels on one unbroken line at %s and %spx", async (locale, width) => {
    setLocale(locale);
    try {
      const longRow = "Search across every workspace and result";
      const sidebar = createElement(PersonalSidebar, { brand: "Perdura", brandAction: null, active: "home", activeTarget: null, labels: { search: longRow, home: "Home", work: "Work", settings: "Settings" }, pinnedLabel: t("personal.navigation.pinned"), pins: [], onNavigate: () => undefined, onOpenWork: () => undefined, onCreateWork: () => undefined, connectionId: "local", entries: [], footer: null });
      const pinned = createElement("section", { className: "personal-sidebar-pins" }, createElement(SidebarGroupLabel, { secondaryAction: createElement("span", null, "2") }, t("personal.navigation.pinned")));
      const frame = renderToStaticMarkup(createElement(PersonalWorkspaceFrame, { navigationRevision: 0, ...closedChat, chatToggle: null, sidebar: () => createElement(Fragment, null, pinned, sidebar), title: "Home", children: createElement(ProductPage, null, "Home") }));
      const page = await renderPage({ markup: frame, viewport: { width, height: 900 } });
      await page.evaluate((lang) => { document.documentElement.lang = lang; }, locale);
      const geometry = await page.evaluate((expectedRow) => {
        const lineCount = (node: HTMLElement) => node.getBoundingClientRect().height <= parseFloat(getComputedStyle(node).fontSize) * 1.8 ? 1 : 2;
        const section = (selector: string) => {
          const node = document.querySelector<HTMLElement>(selector);
          if (node === null) return null;
          const host = node.closest<HTMLElement>("[data-tooltip]") ?? node;
          const style = getComputedStyle(node);
          return { lines: lineCount(node), text: node.textContent, available: host.getAttribute("data-tooltip"), clipped: node.scrollWidth > node.clientWidth + 1, ellipsis: style.textOverflow === "ellipsis" && style.whiteSpace === "nowrap" && style.overflowWrap !== "anywhere" };
        };
        const row = document.querySelector<HTMLElement>(".personal-sidebar-navigation .sidebar-row-shell .sidebar-row-label");
        const rowStyle = row === null ? null : getComputedStyle(row);
        return {
          workspaces: section(".personal-workspace-overview > span"),
          pinned: section(".sidebar-group-label-text"),
          row: row === null || rowStyle === null ? null : { lines: lineCount(row), text: row.textContent, clipped: row.scrollWidth > row.clientWidth + 1, ellipsis: rowStyle.textOverflow === "ellipsis" && rowStyle.whiteSpace === "nowrap", expected: expectedRow },
        };
      }, longRow);
      for (const label of [geometry.workspaces, geometry.pinned]) {
        expect(label).not.toBeNull();
        expect(label!.lines).toBe(1);
        expect(label!.ellipsis).toBe(true);
        expect(label!.text).toBe(label!.available);
        expect((label!.text ?? "").length).toBeGreaterThan(0);
      }
      expect(geometry.row).not.toBeNull();
      expect(geometry.row!.lines).toBe(1);
      expect(geometry.row!.ellipsis).toBe(true);
      expect(geometry.row!.text).toBe(longRow);
    } finally {
      setLocale(Locale.EN);
    }
  });
});

describe("Work tabs", () => {
  const renderPage = useStyledPage();
  it.each(["applications", "settings"] as const)("makes the current %s destination visible through the shared selection colors", async (destination) => {
    const renderDestination = (current: "progress" | typeof destination) => renderToStaticMarkup(createElement(WorkPageLayout, { destination: current, labels, navigationLabel: "Work pages", onNavigate: () => undefined, children: "Current page" }));
    const primary = await renderPage({ markup: renderDestination("progress"), viewport: { width: 1024, height: 844 } });
    const selection = await primary.locator('[aria-current="page"]').evaluate(node => ({ color: getComputedStyle(node).color, background: getComputedStyle(node).backgroundColor }));
    const secondary = await renderPage({ markup: renderDestination(destination), viewport: { width: 1024, height: 844 } });
    const current = secondary.locator('[aria-current="page"]');
    expect(await current.textContent()).toBe(labels[destination]);
    expect(await current.evaluate(node => ({ color: getComputedStyle(node).color, background: getComputedStyle(node).backgroundColor }))).toEqual(selection);
  });

  it.each([[1440, false], [1024, true], [768, false], [390, false]] as const)("keeps primary and secondary navigation inside the page without overlapping at %spx with the chat open %s", async (width, chatOpen) => {
    const page = await renderPage({ markup: markup(chatOpen), viewport: { width, height: 900 } });
    const geometry = await page.evaluate(() => {
      const strip = document.querySelector<HTMLElement>(".personal-work-navigation")!;
      const boxes = [...strip.querySelectorAll<HTMLElement>(".personal-work-primary-tabs > button, .personal-work-secondary-tabs > button")].map((button) => button.getBoundingClientRect());
      const canvas = document.querySelector<HTMLElement>(".product-page-canvas")!.getBoundingClientRect();
      return { count: boxes.length, overflowY: getComputedStyle(strip).overflowY, overflowX: getComputedStyle(strip).overflowX, overlaps: boxes.slice(1).filter((box, index) => Math.round(box.top) === Math.round(boxes[index]!.top) && box.left < boxes[index]!.right).length, outside: boxes.filter((box) => box.left < canvas.left - 1 || box.right > canvas.right + 1).length, stripOverflowsPage: strip.getBoundingClientRect().right > canvas.right + 1 };
    });
    expect(geometry.count).toBe(5);
    // A row too wide for its page scrolls sideways, and only sideways.
    expect(geometry.overflowX).toBe("auto");
    expect(geometry.overflowY).toBe("hidden");
    expect(geometry.overlaps).toBe(0);
    expect(geometry.stripOverflowsPage).toBe(false);
    expect(await page.locator(".personal-work-primary-tabs button").allTextContents()).toEqual([labels.progress, labels.applications, labels.triggers]);
  });
});

describe("chat toggle reading width", () => {
  const renderPage = useStyledPage();
  it.each([[390, 844], [720, 450], [980, 900]])("preserves reading width independently of the chat toggle at %s by %s", async (width, height) => {
    const frame = renderToStaticMarkup(createElement(PersonalWorkspaceFrame, {
      navigationRevision: 0, ...closedChat, sidebar: () => "Navigation", title: null,
      children: createElement(ProductPage, null, createElement("p", { id: "reading-line" }, "A complete statement of the proposal and its authorization conditions. ".repeat(20))),
    }));
    const page = await renderPage({ markup: frame, viewport: { width, height } });
    const text = await page.locator("#reading-line").boundingBox();
    const launcher = await page.locator(".agent-panel-toggle").boundingBox();
    if (text === null || launcher === null) throw new Error("Reading and chat toggle must be present");
    await page.locator(".agent-panel-toggle").evaluate(node => node.remove());
    const withoutLauncher = await page.locator("#reading-line").boundingBox();
    expect(text.width).toBe(withoutLauncher?.width);
    expect(launcher.x + launcher.width).toBeLessThanOrEqual(width);
    expect(text.width).toBeGreaterThanOrEqual(240);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
});

describe("compact workspace navigation", () => {
  const renderPage = useStyledPage();
  it.each([390, 320])("retains separate navigation groups and complete touch targets at %spx", async width => {
    setLocale(Locale.ZH_CN);
    setLocale(Locale.EN);
    const compactLabels = { progress: "进展", files: "文件", triggers: "触发器", applications: "应用", settings: "设置" };
    const frame = renderToStaticMarkup(createElement(PersonalWorkspaceFrame, {
      navigationRevision: 0, ...closedChat, sidebar: () => "Navigation", title: null,
      children: createElement(WorkPageLayout, { destination: "progress", labels: compactLabels, navigationLabel: "Workspace", onNavigate: () => undefined, children: null }),
    }));
    const page = await renderPage({ markup: frame, viewport: { width, height: 844 }, hasTouch: true });
    const geometry = await page.evaluate(() => {
      const buttons = [...document.querySelectorAll<HTMLElement>(".personal-work-navigation button")];
      return buttons.map(button => ({ top: button.getBoundingClientRect().top, width: button.getBoundingClientRect().width, height: button.getBoundingClientRect().height, font: parseFloat(getComputedStyle(button).fontSize) }));
    });
    expect(geometry).toHaveLength(5);
    expect(geometry.every(button => button.width >= 44 && button.height >= 44 && button.font >= 15)).toBe(true);
    if (width === 390) {
      expect(new Set(geometry.map(button => button.top)).size).toBe(1);
    }
    expect(await page.locator(".personal-work-primary-tabs button").count()).toBe(3);
    expect(await page.locator(".personal-work-secondary-tabs button").count()).toBe(2);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
  });
});

describe("phone workspace tabs with long labels", () => {
  const renderPage = useStyledPage();
  it("keeps every English tab whole inside the row at 390px with no page scroll", async () => {
    const longLabels: WorkPageLabels = { progress: "Overview", applications: "Applications", triggers: "Automatic runs", files: "Files", settings: "Settings" };
    const frame = renderToStaticMarkup(createElement(PersonalWorkspaceFrame, {
      navigationRevision: 0, ...closedChat, sidebar: () => "Navigation", title: null,
      children: createElement(WorkPageLayout, { destination: "progress", labels: longLabels, navigationLabel: "Workspace", onNavigate: () => undefined, children: null }),
    }));
    const page = await renderPage({ markup: frame, viewport: { width: 390, height: 844 }, hasTouch: true });
    const geometry = await page.evaluate(() => {
      const strip = document.querySelector<HTMLElement>(".personal-work-navigation")!;
      const row = strip.getBoundingClientRect();
      const buttons = [...strip.querySelectorAll<HTMLElement>("button")].map(button => button.getBoundingClientRect());
      return { count: buttons.length, clipped: buttons.filter(box => box.left < row.left - 1 || box.right > row.right + 1).length, scrolls: strip.scrollWidth > strip.clientWidth, page: document.documentElement.scrollWidth };
    });
    expect(geometry.count).toBe(5);
    expect(geometry.clipped).toBe(0);
    expect(geometry.scrolls).toBe(false);
    expect(geometry.page).toBeLessThanOrEqual(390);
  });
});
