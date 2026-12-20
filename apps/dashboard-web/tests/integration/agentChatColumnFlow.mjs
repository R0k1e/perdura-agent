import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { authenticateDashboard } from "./dashboardAuthentication.mjs";

// Drives the docked Agent chat through the rendered Dashboard and reports what
// a person sees at each stage. The caller asserts on the reported observation.
//   first-use <baseUrl> <locale>
//   column <baseUrl> <locale> <workspace A> <workspace B> <app title>
const [mode, baseUrl, locale = "en-US", ...rest] = process.argv.slice(2);
if (mode === undefined || baseUrl === undefined) throw new Error("agentChatColumnFlow: expected mode and baseUrl");

const captureDirectory = process.env.PERDURA_BROWSER_CAPTURE_DIR === undefined ? undefined : join(process.env.PERDURA_BROWSER_CAPTURE_DIR, locale);
const browser = await chromium.launch({headless: true});
const settle = (page) => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
const capture = async (page, name) => {
  if (captureDirectory === undefined) return;
  await mkdir(captureDirectory, { recursive: true });
  await settle(page);
  await page.screenshot({ path: join(captureDirectory, `${name}.png`), animations: "disabled" });
};
const box = async (locator) => {
  const rect = await locator.boundingBox();
  if (rect === null) throw new Error("agentChatColumnFlow: expected a rendered box");
  return rect;
};

try {
  const page = underObservationBackstop(await browser.newPage({ locale, viewport: { width: 1440, height: 900 } }));
  const open = async (search = "") => {
    await page.goto(new URL(`/dashboard/ui${search}`, baseUrl).toString(), { waitUntil: "domcontentloaded" });
    await authenticateDashboard(page);
  };
  const main = page.locator(".personal-product-main");
  const panel = page.locator(".agent-panel");
  const panelTitle = panel.locator(".personal-agent-title");
  const composer = panel.locator("textarea");
  const toggle = page.locator(".agent-panel-toggle");
  const titleBecomes = (text) => page.waitForFunction((expected) => document.querySelector(".agent-panel .personal-agent-title")?.textContent === expected, text);

  if (mode === "first-use") {
    await open();
    const firstUse = page.locator('.workspace-aside[data-inline="true"]');
    await firstUse.locator("textarea").waitFor({ state: "visible" });
    const starters = firstUse.locator(".chat-starters").getByRole("button");
    await starters.first().waitFor({ state: "visible" });
    const center = await box(main);
    const conversation = await box(firstUse);
    await capture(page, "first-use");
    process.stdout.write(JSON.stringify({
      conversation_in_center: Math.abs(conversation.x - center.x) <= 1 && Math.abs(conversation.width - center.width) <= 1,
      composer_visible: await firstUse.locator("textarea").isVisible(),
      examples: await starters.count(),
      column_shown: await page.locator('.workspace-aside[data-inline="false"] .agent-panel:visible').count() > 0,
      status_shown: await firstUse.locator(".agent-status-line:visible").count() > 0,
      empty_workspaces_shown: await page.locator(".personal-home .surface-empty-state:visible").count() > 0,
      chat_toggle_shown: await toggle.count() > 0,
    }));
  } else if (mode === "column") {
    const [workspaceA, workspaceB, appTitle] = rest;
    if (workspaceA === undefined || workspaceB === undefined || appTitle === undefined) throw new Error("agentChatColumnFlow column: expected two workspace titles and an app title");
    const sidebar = page.locator(".personal-product-sidebar");
    await open();
    await page.locator(".personal-home").waitFor({ state: "visible" });
    await toggle.waitFor({ state: "visible" });

    // On a wide window the column starts open; the one toggle closes it and gives the page its width.
    await composer.waitFor({ state: "visible" });
    await toggle.click();
    await panel.waitFor({ state: "detached" });
    const closedMain = await box(main);
    const closedToggle = await box(toggle);

    // Home: the column reopens beside the page and talks to the Personal Agent.
    await toggle.click();
    await composer.waitFor({ state: "visible" });
    const openMain = await box(main);
    const openPanel = await box(panel);
    const homeTitle = await panelTitle.textContent();
    const homeSelectorShown = await panel.locator(".personal-agent-selector").count() > 0;
    await page.waitForFunction(() => document.querySelector(".agent-panel .agent-status-line")?.getAttribute("data-state") != null);
    const homeStatusState = await panel.locator(".agent-status-line").getAttribute("data-state");
    // One toggle: the open column's close control is the same control in the same place.
    const openToggle = await box(panel.locator(".agent-panel-toggle"));
    const shellBox = await box(page.locator(".personal-product-shell"));
    await composer.fill("A draft for the Personal Agent");
    await capture(page, "home-open");

    // A workspace page: the column follows to that workspace's Agent.
    await sidebar.getByText(workspaceA, { exact: true }).click();
    await titleBecomes(workspaceA);
    const workspaceTabs = await page.locator(".personal-work-navigation button").allTextContents();
    await composer.fill("A draft for the workspace Agent");
    // The title is a selector listing the Personal Agent and this workspace's Agent, the current one marked.
    const selector = panel.locator(".personal-agent-selector");
    const choices = page.locator("[role=menu] [role=menuitemradio]");
    const readChoices = async () => {
      await selector.click();
      await choices.first().waitFor({ state: "visible" });
      return choices.evaluateAll((items) => items.map((item) => ({ label: item.textContent, current: item.getAttribute("aria-checked") === "true" })));
    };
    const choose = async (label) => { await choices.filter({ hasText: label }).click(); };
    const choicesOnWorkspace = await readChoices();
    await choose(homeTitle);
    await titleBecomes(homeTitle);
    const switchedTitle = await panelTitle.textContent();
    const switchedDraft = await composer.inputValue();
    const choicesWhileSwitched = await readChoices();
    await choose(workspaceA);
    await titleBecomes(workspaceA);
    const draftAfterSwitchingBack = await composer.inputValue();
    await capture(page, "workspace-open");

    // A new page's Agent resets the switch.
    await readChoices();
    await choose(homeTitle);
    await titleBecomes(homeTitle);
    await sidebar.getByText(workspaceB, { exact: true }).click();
    await titleBecomes(workspaceB);
    const titleOnOtherWorkspace = await panelTitle.textContent();

    // The divider resizes the column; width and open state survive a reload.
    const aside = page.locator(".workspace-aside").filter({ has: panel });
    const divider = await box(aside.getByRole("separator"));
    const widthBeforeDrag = openPanel.width;
    await page.mouse.move(divider.x + divider.width / 2, divider.y + divider.height / 2);
    await page.mouse.down();
    await page.mouse.move(divider.x + divider.width / 2 - 60, divider.y + divider.height / 2, { steps: 4 });
    await page.mouse.move(divider.x + divider.width / 2 - 120, divider.y + divider.height / 2, { steps: 4 });
    await page.mouse.up();
    const widthAfterDrag = (await box(panel)).width;
    await page.reload({ waitUntil: "domcontentloaded" });
    await authenticateDashboard(page);
    await titleBecomes(workspaceB);
    const widthAfterReload = (await box(panel)).width;
    await sidebar.getByText(workspaceA, { exact: true }).click();
    await titleBecomes(workspaceA);
    const workspaceDraftAfterReload = await composer.inputValue();

    // The Apps center opens an app as its own page; the column talks to its workspace.
    await sidebar.locator(".personal-sidebar-navigation").getByText(locale === "zh-CN" ? "应用" : "Apps", { exact: true }).click();
    // Every owner's apps are listed; open the card of the workspace that owns it.
    await page.locator(".personal-global-apps").getByRole("article").filter({ hasText: workspaceA }).getByText(appTitle, { exact: true }).click();
    const appPage = page.locator(".app-page");
    await appPage.waitFor({ state: "visible" });
    await titleBecomes(workspaceA);
    // The header names the app once the workspace's apps are read.
    await appPage.locator("iframe").waitFor({ state: "attached" });
    await page.waitForFunction(() => document.querySelector(".app-page-workspace")?.textContent !== "");
    const appHeading = await appPage.locator("h1").textContent();
    const appWorkspace = await appPage.locator(".app-page-workspace").textContent();
    const appFrameShown = await appPage.locator("iframe").count() > 0;
    await capture(page, "app-open");
    await page.goBack();
    await page.locator(".personal-global-apps").waitFor({ state: "visible" });
    const centerAfterBack = new URL(page.url()).searchParams.get("center");
    await page.goForward();
    await appPage.waitFor({ state: "visible" });
    await appPage.locator(".app-page-crumb .btn").click();
    await page.locator(".personal-work-navigation").waitFor({ state: "visible" });
    const workspaceLink = new URL(page.url()).searchParams;

    // Closing the column gives the page its full width back.
    await panel.locator(".personal-agent-actions .btn").last().click();
    await panel.waitFor({ state: "detached" });
    const mainAfterClose = await box(main);
    await capture(page, "workspace-closed");

    // A narrow screen: the chat is a bottom sheet, and dragging it down closes it.
    await page.setViewportSize({ width: 390, height: 844 });
    await toggle.click();
    await composer.waitFor({ state: "visible" });
    const sheet = await box(panel);
    await capture(page, "narrow-sheet");
    const grab = await box(aside.locator(".agent-panel-grab"));
    await page.mouse.move(grab.x + grab.width / 2, grab.y + grab.height / 2);
    await page.mouse.down();
    await page.mouse.move(grab.x + grab.width / 2, 600, { steps: 4 });
    await page.mouse.move(grab.x + grab.width / 2, 830, { steps: 4 });
    await page.mouse.up();
    await panel.waitFor({ state: "detached" });

    process.stdout.write(JSON.stringify({
      main_width_closed: closedMain.width,
      main_width_open: openMain.width,
      column_starts_after_page: openPanel.x >= openMain.x + openMain.width - 1,
      column_gutters: { page: openPanel.x - (openMain.x + openMain.width), top: openPanel.y - shellBox.y, right: shellBox.x + shellBox.width - (openPanel.x + openPanel.width), bottom: shellBox.y + shellBox.height - (openPanel.y + openPanel.height) },
      toggle_closed: { x: closedToggle.x, y: closedToggle.y, width: closedToggle.width, height: closedToggle.height },
      toggle_open: { x: openToggle.x, y: openToggle.y, width: openToggle.width, height: openToggle.height },
      home_title: homeTitle,
      home_selector_shown: homeSelectorShown,
      home_status_state: homeStatusState,
      workspace_tabs: workspaceTabs,
      choices_on_workspace: choicesOnWorkspace,
      switched_title: switchedTitle,
      switched_draft: switchedDraft,
      choices_while_switched: choicesWhileSwitched,
      draft_after_switching_back: draftAfterSwitchingBack,
      title_on_other_workspace: titleOnOtherWorkspace,
      width_before_drag: widthBeforeDrag,
      width_after_drag: widthAfterDrag,
      width_after_reload: widthAfterReload,
      workspace_draft_after_reload: workspaceDraftAfterReload,
      app_heading: appHeading,
      app_workspace: appWorkspace,
      app_frame_shown: appFrameShown,
      center_after_back: centerAfterBack,
      workspace_link: { center: workspaceLink.get("center"), has_context: workspaceLink.get("context") !== null },
      main_width_after_close: mainAfterClose.width,
      narrow_sheet: { x: sheet.x, width: sheet.width, bottom: sheet.y + sheet.height, height: sheet.height },
    }));
  } else {
    throw new Error(`agentChatColumnFlow: unsupported mode=${JSON.stringify(mode)}`);
  }
} finally {
  await browser.close();
}
