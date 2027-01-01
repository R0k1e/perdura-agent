import fs from "node:fs/promises";
import path from "node:path";
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import { chromium } from "playwright";
import { underObservationBackstop } from "../tests/integration/observationBackstop.mjs";
const output = path.resolve(process.argv[2] ?? path.join(import.meta.dirname, "../../../demos/component-fixture"));
// Standalone runs use the repository's 300-second runtime observation backstop.
// The gate supplies its declared per-test budget.
const budget = Math.ceil(Number(process.argv[3] ?? 300) * 1000);
assert.ok(Number.isFinite(budget) && budget > 0 && budget <= 2 ** 31 - 1, "Invalid fixture verification budget");
const captures = path.join(output, "captures");await fs.mkdir(captures, {recursive:true});
const headerCaptures = process.env.PERDURA_HEADER_CAPTURES ?? captures;
await fs.mkdir(headerCaptures, {recursive:true});
const receiptsCaptures = process.env.PERDURA_RECEIPTS_CAPTURES ?? captures;
await fs.mkdir(receiptsCaptures, {recursive:true});
const homeCaptures = process.env.PERDURA_HOME_CAPTURES ?? captures;
await fs.mkdir(homeCaptures, {recursive:true});
const firstCaptures = process.env.PERDURA_FIRST_CONVERSATION_CAPTURES ?? captures;
await fs.mkdir(firstCaptures, {recursive:true});
const deadline = AbortSignal.timeout(budget);
const browser = await chromium.launch({headless:true,timeout:budget});const checks=[],errors=[],external=[],sandboxRefusals=[];
const closeOnDeadline = () => { void browser.close({reason:"Fixture verification exhausted its validation budget"}); };
deadline.addEventListener("abort", closeOnDeadline, {once:true});
if(deadline.aborted)closeOnDeadline();
const check=(name,value)=>{assert.deepEqual(errors,[],"JavaScript or fixture errors before: "+name);assert.ok(value,name);checks.push(name);};
const base=pathToFileURL(path.join(output,"index.html")).href;
async function verifyWordmark(brand, description) {
 const wordmark = brand.getByRole("img");
 await wordmark.waitFor();
 const visibleName = (await wordmark.innerText()).trim();
 check(description + " wordmark reads Perdura and matches its accessible name",
   visibleName === "Perdura" && await wordmark.getAttribute("aria-label") === visibleName);
 return visibleName;
}
async function verifyCredentialLayout() {
 const catalog = path.join(output, "catalog", "index.html");
 const destination = process.env.PERDURA_SIGN_IN_CAPTURES ?? captures;
 await fs.mkdir(destination, { recursive: true });
 for (const viewport of [{ width: 390, height: 844 }, { width: 1440, height: 900 }]) {
   for (const locale of ["en", "zh-CN"]) {
     const page = underObservationBackstop(await browser.newPage({ viewport, locale }));
     page.on("pageerror", error => errors.push(error.message));
     try {
       const pairingOrigin = "https://pairing.fixture.test";
       const localOrigin = "http://127.0.0.1";
       await page.route("**/*", async route => {
         const url = new URL(route.request().url());
         if (route.request().isNavigationRequest() && url.pathname === "/" &&
             [localOrigin, pairingOrigin].includes(url.origin)) {
           await route.fulfill({ path: catalog, contentType: "text/html" });
         } else {
           external.push(url.href);
           await route.abort();
         }
       });
       for (const state of ["sign-in", "reconnect", "pairing"]) {
         const pairing = state === "pairing";
         const hash = pairing ? "#code=" + "c".repeat(43) : "";
         await page.goto((pairing ? pairingOrigin : localOrigin) + "/?credential=" + state + "&locale=" + locale + hash);
         const brand = page.locator(".api-sign-in-wordmark");
         const card = page.locator(".runtime-boot-card");
         const heading = card.getByRole("heading", { level: 1 });
         const description = `${viewport.width} ${locale} ${state}`;
         const wordmark = await verifyWordmark(brand, description);
         if (pairing) {
           await card.locator("code").waitFor();
         } else {
           await heading.waitFor();
           const title = (await heading.innerText()).toLowerCase();
           check(description + " heading omits the product name", title.length > 0 && !title.includes(wordmark.toLowerCase()));
           await card.getByRole("button").waitFor();
         }
         if (state === "sign-in") {
           await card.locator("summary").click();
           await card.locator("details code").waitFor();
         }
         await page.evaluate(() => document.fonts.ready);
         check(description + " shares one centred reading column", await card.evaluate((node, locale) => {
           const box = node.getBoundingClientRect();
           const brand = node.previousElementSibling;
           const leftEdges = [brand.querySelector("img"), ...node.querySelectorAll("h1, [role=status], .failure-note, .pairing-code, summary, details > p, button.btn--primary")];
           const text = [brand, ...node.querySelectorAll("h1, [role=status], .pairing-code, summary, details > p")];
           return document.documentElement.lang === locale &&
             document.documentElement.scrollWidth === innerWidth &&
             Math.abs((box.left + box.right) / 2 - innerWidth / 2) <= 1 &&
             leftEdges.every(element => Math.abs(element.getBoundingClientRect().left - box.left) <= 1) &&
             text.every(element => ["start", "left"].includes(getComputedStyle(element).textAlign));
         }, locale));
         await page.screenshot({ path: path.join(destination, `${state}-${locale}-${viewport.width}x${viewport.height}.png`), animations: "disabled" });
       }
     } finally {
       await page.close();
     }

     const shell = underObservationBackstop(await browser.newPage({ viewport, locale }));
     try {
       shell.on("pageerror", error => errors.push(error.message));
       shell.on("request", request => {
         if (/^https?:/.test(request.url())) external.push(request.url());
       });
       await shell.goto(base + "?locale=" + locale);
       if (viewport.width === 390) {
         await shell.locator(".personal-product-navigation-toggle").click();
       }
       await verifyWordmark(shell.locator(".personal-sidebar-brand"), `${viewport.width} ${locale} sidebar`);
       await shell.evaluate(() => document.fonts.ready);
       await shell.screenshot({ path: path.join(destination, `sidebar-${locale}-${viewport.width}x${viewport.height}.png`), animations: "disabled" });
     } finally {
       await shell.close();
     }
   }
 }
}

const activityLocation = dates => "?center=history&item=" + encodeURIComponent(JSON.stringify({
 kind:"history", filter:"all", range:"all", dates, workItemId:null, eventId:null, global:true, presentation:"full",
}));
const globalActivity = activityLocation();
const resultRecord = '.records-row[data-kind="result_submission"]';
const supplierResult = "供应商报价对比与采购建议";
const homeRows = ".home-workspaces .receipt-directory-entry";
const homeBlockRows = (block = "") => `.home-workspaces [data-home-block${block === "" ? "" : `="${block}"`}] .subject-rows > li`;
const overviewRows = ".workspace-overview .receipt-directory-entry";
const workTitle = row => row.locator(".receipt-directory-title strong");
const planGoal = "计算到货总成本并检查异常项";
async function verifyFirstConversation(width, height, locale, theme) {
  const name = `first-${width}x${height}-${locale}-${theme}`;
  const page = underObservationBackstop(await browser.newPage({viewport:{width,height}, locale, colorScheme:theme, reducedMotion:"reduce", hasTouch:width===390}));
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  page.on("request", request => { if (/^https?:/.test(request.url())) external.push(request.url()); });
  await page.clock.setFixedTime(new Date(1793173200 * 1000));
  const go = query => page.goto(base + `?locale=${locale}&theme=${theme}&${query}`);
  const capture = async state => {
    await page.mouse.move(0,0);
    await page.evaluate(() => document.fonts.ready);
    check(name + " " + state + " fits the viewport", await page.evaluate(() => document.documentElement.scrollWidth === innerWidth));
    await page.screenshot({path:path.join(firstCaptures, `${name}-${state}.png`), animations:"disabled"});
  };
  const inline = page.locator('.workspace-aside[data-inline="true"]');
  const home = page.locator(".personal-home");
  const starters = page.locator(".chat-starters button");
  const greeting = page.locator(".personal-first-use-guide h1");
  const composer = page.locator(".task-chat-textarea:visible");
  const viewport = page.locator(".agent-thread-viewport:visible");
  const waitForFirstMessageAtTop = async () => {
    await page.waitForFunction(() => {
      const first = document.querySelector(".agent-thread-viewport .chat-bubble-row--user");
      const thread = first?.closest(".agent-thread-viewport");
      if (!thread || thread.scrollTop >= 5 || thread.scrollHeight - thread.clientHeight <= 100) return false;
      const row = first.getBoundingClientRect();
      const box = thread.getBoundingClientRect();
      return row.height > 0 && row.bottom > box.top && row.top < box.bottom;
    });
  };
  const status = page.locator(".personal-agent-heading .agent-status-line:visible");
  const navigation = page.locator(".personal-product-navigation-toggle");
  const sidebar = page.locator(".personal-sidebar");
  const goFromSidebar = async index => {
    if (width === 390) await navigation.click();
    await sidebar.locator(".personal-sidebar-navigation > :first-child button").nth(index).click();
  };
  try {
    await go("fixture=first-run");
    await greeting.waitFor();
    check(name + " invites the first message with one composer and four starters", await composer.count() === 1 && await starters.count() === 4
      && await starters.first().evaluate(button => Boolean(document.querySelector(".task-chat-textarea").compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING)));
    check(name + " invitation omits Agent status and the empty workspace notice", await status.count() === 0
      && await page.locator(".personal-product-content .surface-empty-state:visible").count() === 0 && await home.count() === 0);
    await capture("welcome");

    const prompt = (await starters.first().innerText()).trim();
    await starters.first().click();
    await page.waitForFunction(expected => document.activeElement?.value === expected, prompt);
    check(name + " starter fills the editable draft without sending", prompt !== "" && await composer.isEditable()
      && await page.locator(".chat-bubble-row--user:visible").count() === 0);
    const draft = "My unfinished request";
    await composer.fill(draft);
    await starters.first().click();
    await page.waitForFunction(expected => document.activeElement?.value === expected, draft + "\n\n" + prompt);
    check(name + " starter appends to the person's existing draft", await composer.inputValue() === draft + "\n\n" + prompt);
    await page.locator(".task-chat-send:visible").click();
    const firstMessage = page.locator(".chat-bubble-row--user:visible");
    await firstMessage.waitFor();
    await status.waitFor();
    check(name + " first message fills Home with the conversation", await inline.isVisible() && await greeting.count() === 0
      && await starters.count() === 0 && await home.count() === 0 && await inline.evaluate(node => {
        const surface = node.getBoundingClientRect();
        const center = document.querySelector(".personal-product-main").getBoundingClientRect();
        return Math.abs(surface.width - center.width) <= 2 && surface.height > innerHeight * 0.8;
      }));
    await capture("conversation");

    await goFromSidebar(2);
    await inline.waitFor({state:"hidden"});
    await goFromSidebar(1);
    await inline.waitFor();
    await firstMessage.waitFor();
    check(name + " navigating Home returns to the same Personal conversation", await firstMessage.innerText().then(text => text.includes(draft))
      && await starters.count() === 0);

    await page.evaluate(() => window.dispatchEvent(new Event("fixture:first-replies")));
    await page.locator('[data-chat-message-id="first-reply-23"]:visible').waitFor();
    await composer.fill("Draft across the layout change");
    // The first row may already be mounted outside the reader's viewport.
    await viewport.evaluate(async node => {
      if (node.scrollTop === 0) return;
      const scrolled = new Promise(resolve => node.addEventListener("scroll", resolve, {once:true}));
      node.scrollTop = 0;
      await scrolled;
    });
    await waitForFirstMessageAtTop();
    await page.evaluate(() => window.dispatchEvent(new Event("fixture:first-workspace")));
    await home.locator(homeBlockRows("working")).first().waitFor();
    if (width === 390) {
      // A phone sheet would cover the new workspace rows, so it waits to be opened.
      check(name + " the first workspace leaves the phone sheet closed over Home", await page.locator(".workspace-aside .agent-panel").count() === 0);
      await page.locator(".agent-panel-toggle-slot button").click();
    }
    await page.locator('.workspace-aside[data-inline="false"] .task-chat-textarea:visible').waitFor();
    check(name + " the first workspace brings back Home and the conversation beside it", await home.getByRole("searchbox").isVisible()
      && await inline.count() === 0 && await composer.inputValue() === "Draft across the layout change");
    // The composer mounts before the virtual rows finish restoring their anchor.
    await waitForFirstMessageAtTop();
    check(name + " the conversation keeps its earlier reading position", await firstMessage.isVisible()
      && await viewport.evaluate(node => node.scrollTop < 5 && node.scrollHeight - node.clientHeight > 100));
    await capture("workspace");

    await go("fixture=internal-failure&center=work&connection=local&context=reports&page=progress");
    const card = page.locator(".workspace-overview-failure");
    const notice = page.locator(".conversation-run-failure");
    const cause = card.locator(".run-failure-cause");
    const recorded = card.locator(".failure-note__details");
    await cause.waitFor();
    if (width === 390) {
      check(name + " the phone sheet starts closed over the workspace", await page.locator('.workspace-aside[data-inline="false"] .agent-panel').count() === 0);
    }
    // The cause reads in the reader's words; the runtime's recorded sentence stays in the details beside it.
    const diagnostic = await recorded.textContent() ?? "";
    check(name + " workspace failure states its cause and keeps the recorded exception in its details", !(await cause.innerText()).includes("ValueError")
      && diagnostic.includes("ValueError") && diagnostic.includes("ledger.json"));
    await card.scrollIntoViewIfNeeded();
    await capture("workspace-failure");
    const verifyDownload = async failure => {
      const downloaded = page.waitForEvent("download");
      await failure.getByRole("button").last().click();
      const archive = await downloaded;
      check(name + " failure downloads the selected Run diagnosis", archive.suggestedFilename() === "reports-run.zip" && await archive.failure() === null);
    };
    await verifyDownload(card);

    if (!(await notice.isVisible())) await page.locator(".agent-panel-toggle-slot button").click();
    await notice.waitFor();
    check(name + " conversation shows the same diagnostic", await notice.locator(".failure-note__details").textContent() === diagnostic);
    await capture("conversation-failure");
    await verifyDownload(notice);
  } finally {
    await page.close();
  }
}

async function verifyHomeNow(width, height, locale, theme) {
  const name = `now-${width}x${height}-${locale}-${theme}`;
  const page = underObservationBackstop(await browser.newPage({viewport:{width,height}, colorScheme:theme, reducedMotion:"reduce", timezoneId:"Asia/Singapore", hasTouch:width===390}));
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  page.on("request", request => { if (/^https?:/.test(request.url())) external.push(request.url()); });
  const capture = async (state, block) => {
    if (block !== undefined) await block.scrollIntoViewIfNeeded();
    await page.mouse.move(0,0);
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({path:path.join(homeCaptures, `${name}-${state}.png`), animations:"disabled"});
  };
  const blocks = page.locator(".home-block");
  const rows = block => page.locator(homeBlockRows(block));
  const region = block => page.locator(`[data-home-block="${block}"]`);
  try {
    await page.clock.setFixedTime(new Date(1793173200 * 1000));
    await page.goto(base + `?locale=${locale}&theme=${theme}&fixture=home-many`);
    const card = rows("waiting").first().locator(".personal-inline-decision");
    const confirm = card.locator(".agent-ask-actions button").first();
    await card.waitFor();
    const counts = await Promise.all(["waiting","working","next","idle"].map(block => rows(block).count()));
    check(name + " renders all waiting and working rows and both five-row previews", JSON.stringify(counts) === JSON.stringify([2,3,5,5]));
    check(name + " opens Home without per-workspace receipt requests",await page.evaluate(() => window.fixtureReceiptReads.length === 0));
    const times = await rows("next").locator("time").evaluateAll(nodes => nodes.map(node => Number(new Date(node.dateTime))));
    check(name + " orders triggers by time and shows receipt activity in working rows", times.every((time,index) => index===0 || time>=times[index-1]) && await rows("working").locator("time").count()===3);
    check(name + " fits every block inside the viewport",await blocks.evaluateAll(nodes => nodes.every(node => node.scrollWidth <= node.clientWidth && node.getBoundingClientRect().right <= innerWidth)));
    await capture("head");
    await capture("working",region("working"));
    await capture("next",region("next"));
    await capture("idle",region("idle"));
    for (const [block,count] of [["next",6],["idle",25]]) {
      const show = region(block).locator("button[aria-expanded]");
      await show.click();
      check(name + " shows every " + block + " row",await rows(block).count()===count && await show.getAttribute("aria-expanded")==="true");
      await show.click();
      check(name + " restores the " + block + " preview",await rows(block).count()===5);
    }
    const second = rows("waiting").last();
    const disclosure = second.locator("button[aria-expanded]");
    await disclosure.click();
    await second.locator(".personal-inline-decision").waitFor();
    await rows("waiting").first().locator("button[aria-expanded]").click();
    await card.waitFor();
    await confirm.click();
    await rows("waiting").nth(1).waitFor({state:"detached"});
    check(name + " answering from Home removes the settled request",await rows("waiting").count()===1);
    await page.locator(".home-workspaces").getByRole("searchbox").fill(locale==="en" ? "Project 26" : "项目 26");
    check(name + " search replaces all blocks with one matching result",await blocks.count()===0 && await page.locator(homeRows).count()===1);
    await capture("search");
  } finally {
    await page.close();
  }
}

// Summary figures state one Cost, with the model usage it was spent on as a
// line of its own, input then output, and no figure of their own for usage.
async function checkCostCarriesUsage(name, figures) {
  await figures.locator('[data-figure="cost"]').waitFor();
  const usage = await figures.evaluate(list => {
    const cost = list.querySelector('[data-figure="cost"] dd');
    const line = cost?.querySelector(":scope > .work-figure-usage");
    return {
      separate: list.querySelectorAll('[data-figure="usage"]').length,
      parts: line == null ? [] : [...line.children].map(part => part.textContent.trim()),
      below: line != null && line.getBoundingClientRect().top > cost.getBoundingClientRect().top
        && line.getBoundingClientRect().right <= list.getBoundingClientRect().right + 1,
    };
  });
  check(name + " states Cost with its usage line and no Model usage figure", usage.separate === 0
    && usage.parts.length === 2 && usage.parts.every(part => /\d/u.test(part)) && usage.below);
}

async function verifyWorkspaceHeader(width, height, locale) {
  const name = `workspace-${width}x${height}-${locale}`;
  const page = underObservationBackstop(await browser.newPage({viewport:{width,height}, reducedMotion:"reduce", timezoneId:"Asia/Singapore", hasTouch:width===390}));
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  page.on("request", request => { if (/^https?:/.test(request.url())) external.push(request.url()); });
  await page.clock.setFixedTime(new Date(1793173200 * 1000));
  const location = `?fixture=workspace-header&locale=${locale}`;
  const head = page.locator(".personal-work-head");
  const goal = head.locator(".personal-work-goal-text");
  const disclosure = head.locator("button[aria-expanded][aria-controls]").last();
  const figures = head.locator(".work-figure");
  const capture = state => page.screenshot({path:path.join(headerCaptures, `${name}-${state}.png`), animations:"disabled"});
  const checkWorkRows = async (list, view) => {
    const numbers = title => list.locator(".receipt-directory-entry").filter({hasText:title}).locator(":is(.receipt-directory-number, .receipt-directory-figure):visible");
    const uncounted = numbers("Confirm invoice totals");
    const counted = numbers("Reconcile delivery charges");
    await uncounted.first().waitFor();
    const values = cells => cells.evaluateAll(nodes => nodes.map(node => [...node.childNodes].filter(part => part.nodeType === Node.TEXT_NODE).map(part => part.textContent).join("").trim()));
    check(name + " " + view + " distinguishes uncounted time and cost from counted zero cost", JSON.stringify(await values(uncounted)) === JSON.stringify(["—", "—"])
      && (await values(counted)).length === 2 && (await values(counted))[0].includes("12")
      && (await values(counted))[1] === new Intl.NumberFormat(locale,{style:"currency",currency:"USD"}).format(0));
  };
  try {
    let overviewHeader;
    for (const tab of ["progress", "applications", "triggers", "files", "settings"]) {
      await page.goto(base + location + "&center=work&connection=local&context=supplier&page=" + tab);
      await figures.last().waitFor();
      await disclosure.waitFor();
      await page.evaluate(() => document.fonts.ready);
      const content = await head.locator(".page-head").evaluate(node => [...node.children].map(child => child.innerText));
      overviewHeader ??= content;
      check(name + " " + tab + " has the same four header regions", content.length === 4 && JSON.stringify(content) === JSON.stringify(overviewHeader)
        && await figures.count() === 3 && await goal.evaluate(node => getComputedStyle(node).webkitLineClamp === "1" && node.scrollHeight > node.clientHeight));
      check(name + " " + tab + " header fits the viewport", await head.evaluate(node => node.getBoundingClientRect().right <= innerWidth && node.scrollWidth <= node.clientWidth));
      await capture(tab);
      if (tab === "progress") {
        await checkCostCarriesUsage(name + " overview", head.locator(".work-figures"));
        await checkWorkRows(page.locator(".workspace-overview"), "Overview");
        await disclosure.click();
        check(name + " discloses the complete workspace instructions", await disclosure.getAttribute("aria-expanded") === "true"
          && await goal.evaluate(node => node.scrollHeight === node.clientHeight));
        await disclosure.click();
        const panel = page.locator(".agent-panel");
        if (!await panel.isVisible()) await page.locator(".agent-panel-toggle").click();
        const panelStatus = panel.locator('.agent-status-line[data-timer="true"] .agent-status-label');
        await panelStatus.waitFor();
        check(name + " workspace and conversation state the same timer", await head.locator(".page-head-status[data-tone=wait] strong").textContent() === await panelStatus.textContent());
        await capture("conversation");
      }
    }
    await page.goto(base + location + "&center=receipts");
    const receipts = page.locator(".personal-global-results");
    await checkWorkRows(receipts, "Receipts");
    const cost = receipts.locator(".work-figure").nth(2);
    await cost.locator("dd > .work-figure-note").waitFor();
    await checkCostCarriesUsage(name + " Receipts", receipts.locator(".work-figures--period"));
    check(name + " rounds the period cost to cents", await cost.locator("dd").evaluate(node => node.firstChild.textContent) === new Intl.NumberFormat(locale, {style:"currency",currency:"USD"}).format(0.103));
    check(name + " Receipts preserves the subscription cost line", (await cost.locator("dd > .work-figure-note").textContent()).trim() !== "");
    await page.evaluate(() => document.fonts.ready);
    check(name + " subscription line fits without breaking its label", await cost.locator("dd > .work-figure-note").evaluate(node => {
      const text = document.createRange();
      text.selectNodeContents(node);
      const [line, ...rest] = text.getClientRects();
      return rest.length === 0 && line.width <= node.getBoundingClientRect().width;
    }));
    const panel = page.locator(".agent-panel");
    if (await panel.isVisible()) await panel.locator(".personal-agent-actions .btn").last().click();
    await receipts.evaluate(node => node.scrollTo(0, 0));
    await capture("receipts");
  } finally {
    await page.close();
  }
}

async function checkChoiceList(page, trigger, name) {
  await trigger.click();
  const list = page.getByRole("listbox");
  await list.waitFor();
  check(name + " keeps the list on screen and displays complete option labels", await list.evaluate(node => {
    const bounds = node.getBoundingClientRect();
    const labels = [...node.querySelectorAll('[role="option"] .select-option__label')];
    return bounds.left >= 0 && bounds.right <= innerWidth && bounds.top >= 0 && bounds.bottom <= innerHeight
      && labels.length > 0 && labels.every(label => label.scrollWidth <= label.clientWidth && label.scrollHeight <= label.clientHeight);
  }));
  return list;
}

// A Receipts row draws one surface, its entry's band, at rest and under the
// pointer: nothing inside it paints a background of its own. Status and unread
// marks are marks, and a result chip is its own control.
async function checkOneRowSurface(name, page, rows) {
  const surfaces = entry => [getComputedStyle(entry).backgroundColor, [...entry.querySelectorAll("*")].filter(node => {
    if (node.closest(".status-dot, .unread-dot, .receipt-directory-results") !== null) return false;
    const background = getComputedStyle(node).backgroundColor;
    return background !== "rgba(0, 0, 0, 0)" && background !== "transparent";
  }).length];
  const atRest = await rows.evaluateAll(entries => entries.map(entry => [...entry.querySelectorAll("*")].filter(node => {
    if (node.closest(".status-dot, .unread-dot, .receipt-directory-results") !== null) return false;
    const background = getComputedStyle(node).backgroundColor;
    return background !== "rgba(0, 0, 0, 0)" && background !== "transparent";
  }).length));
  check(name + " draws no surface inside any row at rest", atRest.length > 0 && atRest.every(count => count === 0));
  for (const index of [0, 1, 2]) {
    const row = rows.nth(index);
    await row.locator(".receipt-directory-row").hover();
    const [band, inner] = await row.evaluate(surfaces);
    check(name + ` row ${index} under the pointer draws only its band`, band !== "rgba(0, 0, 0, 0)" && inner === 0);
  }
  await page.mouse.move(0, 0);
}

// A narrow Receipts list, beside the chat column at 1024 or on a phone, has no
// figure columns: no column header shows, and the line under each row's title
// states its state, active time and cost.
async function checkNarrowRows(name, page, rows) {
  check(name + " shows no column header", await page.locator(".personal-global-results .receipt-directory-labels").evaluateAll(nodes => nodes.every(node => node.getClientRects().length === 0)));
  const lines = await rows.evaluateAll(entries => entries.map(entry => {
    const box = node => node === null || node.getClientRects().length === 0 ? null : node.getBoundingClientRect();
    const title = box(entry.querySelector(".receipt-directory-title"));
    const state = box(entry.querySelector(".receipt-directory-state"));
    const figures = [...entry.querySelectorAll(".receipt-directory-figure")].map(box);
    const columns = [...entry.querySelectorAll(".receipt-directory-number")].map(box);
    if (title === null || state === null || figures.length !== 2 || figures.includes(null) || columns.some(column => column !== null)) return false;
    const middle = rect => rect.top + rect.height / 2;
    return state.top >= title.bottom - 1 && figures.every(figure => Math.abs(middle(figure) - middle(state)) <= state.height / 2 && figure.left >= state.right - 1);
  }));
  check(name + " states every row's state, active time and cost on the line under its title", lines.length > 0 && lines.every(Boolean));
}

// A figure's value, its time, a count or one usage part, never breaks across
// lines, and stays inside its own cell.
async function checkFiguresWhole(name, figures) {
  await figures.locator(".work-figure dd").first().waitFor();
  const values = await figures.evaluate(list => [...list.querySelectorAll(".work-figure dd")].flatMap(dd => {
    const cell = dd.closest(".work-figure").getBoundingClientRect();
    const parts = [...dd.childNodes].filter(node => node.nodeType === Node.TEXT_NODE && node.textContent.trim() !== "")
      .concat([...dd.querySelectorAll(".work-figure-usage > span")].map(span => span.firstChild).filter(node => node !== null));
    return parts.map(node => {
      const range = document.createRange();
      range.selectNodeContents(node);
      const rects = [...range.getClientRects()].filter(rect => rect.width > 0);
      return { text: node.textContent, lines: new Set(rects.map(rect => Math.round(rect.top))).size, inside: rects.every(rect => rect.left >= cell.left - 1 && rect.right <= cell.right + 1) };
    });
  }));
  const broken = values.filter(value => value.lines !== 1 || !value.inside);
  check(name + " keeps every figure value on one line inside its cell" + (broken.length === 0 ? "" : ` ${JSON.stringify(broken)}`), values.length > 0 && broken.length === 0);
}

// Beside the chat column at 1024, or on a phone, the Receipts list is narrow;
// each row still states its title and state whole.
async function verifyReceiptsBesideChat(locale, width = 1024, height = 768) {
  const besideChat = width > 700;
  const name = `receipts-${width}x${height}-${locale}-${besideChat ? "beside-chat" : "narrow"}`;
  const page = underObservationBackstop(await browser.newPage({viewport:{width,height}, reducedMotion:"reduce", timezoneId:"Asia/Singapore", hasTouch:!besideChat}));
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  page.on("request", request => { if (/^https?:/.test(request.url())) external.push(request.url()); });
  try {
    await page.clock.setFixedTime(new Date(1793173200 * 1000));
    await page.goto(base + `?locale=${locale}&center=receipts&fixture=receipt-history&longWorkspaceName=1&from=all`);
    const rows = page.locator(".personal-global-results .receipt-directory-entry");
    await rows.first().waitFor();
    if (besideChat) {
      const chat = page.locator(".workspace-aside .agent-panel");
      if (await chat.count() === 0) await page.locator(".agent-panel-toggle-slot button").click();
      await chat.waitFor();
      check(name + " keeps the chat open beside the Receipts list", await page.locator(".personal-global-results").evaluate((list, aside) => list.getBoundingClientRect().right <= aside.getBoundingClientRect().left, await chat.elementHandle()));
    }
    await page.evaluate(() => document.fonts.ready);
    await checkNarrowRows(name, page, rows);
    const whole = await rows.evaluateAll(entries => entries.map(entry => [entry.querySelector(".receipt-directory-title strong"), entry.querySelector(".receipt-directory-state")]
      .map(node => node !== null && node.textContent.trim() !== "" && node.getBoundingClientRect().width > 0
        && node.scrollWidth <= node.clientWidth + 1 && node.scrollHeight <= node.clientHeight + 1)));
    check(name + " shows every row's title and state whole", whole.length > 0 && whole.every(([title, state]) => title && state));
    await checkFiguresWhole(name, page.locator(".personal-global-results .work-figures--period"));
    check(name + " fits the viewport", await page.evaluate(() => document.documentElement.scrollWidth === innerWidth));
    await page.screenshot({path:path.join(receiptsCaptures, `${name}.png`), animations:"disabled"});
    await checkOneRowSurface(name, page, rows);
  } finally {
    await page.close();
  }
}

// The diagnostics inventory below the attention list: the runtime figures, the
// startup phases, storage and the Context rail. In Chinese, every word on it is
// Chinese; only identifiers, workspace names, product names and unit symbols stay.
async function verifyDiagnostics(width, height, locale) {
  const name = `diagnostics-${width}x${height}-${locale}`;
  const page = underObservationBackstop(await browser.newPage({viewport:{width,height}, reducedMotion:"reduce", timezoneId:"Asia/Singapore", hasTouch:width === 390}));
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  page.on("request", request => { if (/^https?:/.test(request.url())) external.push(request.url()); });
  try {
    await page.clock.setFixedTime(new Date(1793173200 * 1000));
    await page.goto(base + `?locale=${locale}&center=settings&section=diagnostics&connection=local`);
    await page.locator(".observability-storage-grid .metric").first().waitFor();
    await page.locator(".observability-rail-state").first().waitFor();
    const words = await page.evaluate(() => {
      const names = [...document.querySelectorAll(".observability-rail-row-name")].map(node => node.textContent ?? "");
      const parts = [...document.querySelectorAll(".observability-page .metric, .observability-rail-heading, .observability-rail-state")].map(node => {
        const copy = node.cloneNode(true);
        for (const identifier of copy.querySelectorAll("code, .observability-rail-row-name")) identifier.remove();
        return copy.textContent ?? "";
      });
      let shown = parts.join(" ");
      for (const workspace of names) shown = shown.replaceAll(workspace, "");
      // The glossary keeps the technical term CodeRun on technical evidence.
      return shown.replace(/\b(?:HTTP|Python|Seatbelt|Bubblewrap|[KMG]?B)\b/g, "").replaceAll("CodeRun", "").match(/[A-Za-z]+/g) ?? [];
    });
    if (locale === "zh-CN") check(name + " words every inventory state, tier and label in Chinese", words.length === 0);
    check(name + " fits the viewport", await page.evaluate(() => document.documentElement.scrollWidth === innerWidth));
    await page.screenshot({path:path.join(captures, `${name}.png`), animations:"disabled", fullPage:true});
  } finally {
    await page.close();
  }
}

async function verifyReceipts(width, height, locale, theme) {
  const name = `receipts-${width}x${height}-${locale}-${theme}`;
  const page = underObservationBackstop(await browser.newPage({viewport:{width,height}, colorScheme:theme, reducedMotion:"reduce", timezoneId:"Asia/Singapore", hasTouch:width===390}));
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
  page.on("request", request => { if (/^https?:/.test(request.url())) external.push(request.url()); });
  await page.clock.setFixedTime(new Date(1793173200 * 1000));
  const go = query => page.goto(base + `?locale=${locale}&theme=${theme}${query}`);
  const capture = state => page.screenshot({path:path.join(receiptsCaptures, `${name}-${state}.png`), animations:"disabled"});
  const receipts = page.locator(".personal-global-results");
  const figures = receipts.locator(".work-figure");
  const values = () => figures.locator("dd").allTextContents();
  const links = figures.getByRole("link");
  const hasFiveFigures = async () => await figures.count() === 5 && await links.count() === 2
    && await receipts.locator(".page-head p").count() === 0;
  const showsZeroes = async () => await hasFiveFigures() && (await values()).every(value => /^\D*0(?:\.00)?\D*$/u.test(value));
  const rows = receipts.locator(".receipt-directory-row");
  const empty = receipts.locator(".surface-empty-state");
  const action = empty.getByRole("button");
  const controls = receipts.locator(".results-filter-toolbar").locator(".search-field,.select-trigger");
  const [workspace, order] = [receipts.locator(".select-trigger").nth(0), receipts.locator(".select-trigger").nth(1)];
  const geometry = (relative = false) => controls.evaluateAll((nodes, relative) => {
    const top = relative ? nodes[0].getBoundingClientRect().top : 0;
    return nodes.map(node => {
      const {x,y,width,height} = node.getBoundingClientRect();
      return [x,y-top,width,height];
    });
  }, relative);
  const emptyTitle = async () => {
    await action.waitFor();
    check(name + " empty state stays inside the list and offers one action", await action.count() === 1 && await empty.evaluate(node => {
      const box = node.getBoundingClientRect();
      const list = node.parentElement.getBoundingClientRect();
      return box.height > 0 && box.left >= list.left && box.right <= list.right && box.left >= 0 && box.right <= innerWidth;
    }));
    return empty.locator("strong").innerText();
  };
  try {
    await go("&center=receipts&fixture=receipts-loading");
    await receipts.locator(".page-head .loading-indicator").waitFor();
    check(name + " shows pending period totals without displaying zeroes", await figures.count() === 0);
    await capture("loading");
    await page.evaluate(() => window.releaseFixtureProgress());
    await figures.last().waitFor();

    await go("&center=receipts&fixture=receipts-empty");
    const instanceTitle = await emptyTitle();
    await figures.last().waitFor();
    check(name + " empty instance shows five zero figures without a summary", await showsZeroes());
    await capture("empty-instance");
    await action.click();
    await page.locator('.workspace-aside[data-inline="true"] .task-chat-textarea').waitFor();
    check(name + " empty-instance action opens the Home composer", !new URL(page.url()).searchParams.has("center"));

    await go("&center=receipts&fixture=receipts-messages-only");
    const message = links.first();
    await message.waitFor();
    check(name + " message-only period retains all figures", await hasFiveFigures() && Number(await message.textContent()) === 1);
    for (const link of await links.all()) {
      const cell = link.locator("../..");
      const background = () => cell.evaluate(node => getComputedStyle(node).backgroundColor);
      const resting = await background();
      const box = await cell.locator("dt").boundingBox();
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      check(name + " hovering the whole cell changes its background", await background() !== resting);
      await page.mouse.move(0, 0);
      await link.focus();
      check(name + " focused figure keeps its background and normal text styling", await background() !== resting && await link.evaluate(node => {
        const style = getComputedStyle(node);
        return style.color === getComputedStyle(node.parentElement).color && style.textDecorationLine === "none";
      }));
      await link.blur();
    }
    const label = message.locator("../../dt");
    const box = await label.boundingBox();
    await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
    await page.waitForURL(url => url.searchParams.has("item"));
    check(name + " clicking the label area opens received activity", JSON.parse(new URL(page.url()).searchParams.get("item")).filter === "replies");
    await page.goBack();
    await message.waitFor();
    await capture("message-only");

    await go("&center=receipts&fixture=receipt-history&from=2026-10-27");
    const periodTitle = await emptyTitle();
    await figures.last().waitFor();
    check(name + " empty period shows five zero figures without a summary", await showsZeroes());
    await capture("empty-period");
    await action.click();
    await rows.first().waitFor();
    check(name + " period action restores work from other dates", new URL(page.url()).searchParams.get("from") === "all");
    await page.reload();
    await rows.first().waitFor();

    await go("&center=receipts&fixture=receipt-history&longWorkspaceName=1&from=2026-10-22&through=2026-10-28");
    await rows.first().waitFor();
    await page.evaluate(() => document.fonts.ready);
    const before = await geometry();
    const orderList = await checkChoiceList(page, order, name + " order");
    await capture("order-options");
    await orderList.locator('[role="option"][data-value="recent"]').click();
    check(name + " picking recency leaves all three controls in place", before.length === 3 && JSON.stringify(await geometry()) === JSON.stringify(before));
    const beforeWorkspace = await geometry(true);
    const periodValues = await values();
    const workspaceList = await checkChoiceList(page, workspace, name + " workspace");
    await capture("workspace-options");
    await workspaceList.locator('[role="option"][data-value="website"]').click();
    check(name + " picking a long workspace name leaves all three controls in place", JSON.stringify(await geometry(true)) === JSON.stringify(beforeWorkspace));
    check(name + " workspace filter keeps the same figure row", await hasFiveFigures() && JSON.stringify(await values()) === JSON.stringify(periodValues));
    await workspace.click();
    await workspaceList.locator('[role="option"][data-value="supplier"]').click();
    const archive = receipts.getByRole("checkbox");
    await archive.uncheck();
    const search = receipts.getByRole("searchbox");
    await search.fill("does-not-match-any-fixture-work");
    const filteredTitle = await emptyTitle();
    check(name + " shows three distinct explanations", new Set([instanceTitle, periodTitle, filteredTitle]).size === 3);
    await capture("empty-filtered");
    await action.click();
    await receipts.locator(".receipt-directory-title strong").filter({hasText:"Old project handover"}).waitFor();
    check(name + " clear action resets search, workspace and archive filters within the current period", await search.inputValue() === "" && await archive.isChecked() && new URL(page.url()).searchParams.get("from") === "2026-10-22");

    check(name + " statistics use equal-width cells", await figures.evaluateAll(cells => {
      const widths = cells.map(cell => cell.getBoundingClientRect().width);
      return Math.max(...widths) - Math.min(...widths) < 1;
    }));
    check(name + " archived control is right-aligned with the filter chips", await archive.evaluate(input => {
      const label = input.closest("label");
      const row = label.closest(".receipt-filter-row");
      const control = label.getBoundingClientRect();
      const chips = row.querySelector("[role=group]").getBoundingClientRect();
      const middle = control.top + control.height / 2;
      return Math.abs(control.right - row.getBoundingClientRect().right) <= 1
        && middle >= chips.top && middle <= chips.bottom;
    }));
    await capture("layout");

    const legacyActivity = "&center=work&connection=local&context=supplier&page=records&fixture=receipt-activity";
    const activityPage = page.locator(".personal-context-activity,.personal-global-activity");
    const parseFocus = () => JSON.parse(new URL(page.url()).searchParams.get("item"));
    const highlighted = activityPage.locator("[data-record-highlighted]");
    const overview = page.locator(".workspace-overview");
    const workspaceActivity = overview.locator(".workspace-activity-link");
    const unassigned = activityPage.locator('[data-record-key*="workspace-unassigned"]');
    const selectScope = async scope => {
      await activityPage.locator(".activity-scope-control .select-trigger").click();
      await page.locator(`[role="option"][data-value="${scope}"]`).click();
    };
    await go("&center=work&connection=local&context=supplier&fixture=receipt-activity");
    await workspaceActivity.waitFor();
    check(name + " workspace has one Activity link outside its tabs and sidebar",
      await workspaceActivity.count() === 1 && await page.locator(".personal-work-navigation button").count() === 5
      && !await page.locator(".personal-sidebar [href*='page=records']").count());
    check(name + " rounds work-list cost to cents", await overview.locator(".receipt-directory-entry").first().locator(".receipt-directory-number").last().evaluate(node =>
      [...node.childNodes].find(part => part.nodeType === Node.TEXT_NODE)?.textContent)
      === new Intl.NumberFormat(locale, {style:"currency",currency:"USD"}).format(0.103));
    await workspaceActivity.scrollIntoViewIfNeeded();
    await capture("workspace-overview");
    await overview.locator(".receipt-directory-row").first().click();
    const receipt = page.getByRole("dialog").locator(".receipt-paper");
    const recordLine = receipt.locator(".receipt-row").first();
    await recordLine.waitFor();
    check(name + " record line has a chevron and a nonvisual action name", await recordLine.locator(".receipt-row-caret[aria-hidden=true]").count() === 1
      && await recordLine.locator(".sr-only").textContent() !== "");
    const checkPaperContrast = paper => paper.evaluate(node => {
      const { color, backgroundColor } = getComputedStyle(node);
      const luminance = rgb => rgb.match(/\d+/g).slice(0,3).map(Number).map(value => value / 255)
        .map(value => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
        .reduce((total, value, index) => total + value * [0.2126,0.7152,0.0722][index], 0);
      const [dark, light] = [luminance(color), luminance(backgroundColor)].sort((a,b) => a - b);
      return (light + 0.05) / (dark + 0.05) >= 4.5;
    });
    check(name + " receipt dialog paper has readable contrast", await checkPaperContrast(receipt));
    const receiptGoal = await receipt.locator(".personal-work-goal-text").textContent();
    await capture("receipt-dialog");
    await recordLine.click();
    await highlighted.waitFor();
    check(name + " Activity scrolls to the receipt entry after reading older pages", await highlighted.evaluate(row => {
      const r = row.getBoundingClientRect();
      return r.top >= 0 && r.bottom <= innerHeight;
    }) && await page.evaluate(() => window.fixtureActivityReads.some(read => read.cursor !== null)));
    const initialKey = parseFocus().recordKey;
    const itemScopeUrl = page.url();
    const receiptId = parseFocus().workItemId;
    check(name + " highlights the exact entry in the work scope", await highlighted.getAttribute("data-record-key") === initialKey && !await unassigned.count());
    await capture("activity-work");
    await activityPage.evaluate(node => node.closest(".product-page").scrollTo(0, 0));
    check(name + " Activity path retains the Receipts link on one line", await activityPage.locator(".personal-history-scope a").first().evaluate(link => {
      const text = document.createRange();
      text.selectNodeContents(link);
      return text.getClientRects().length === 1 && link.getBoundingClientRect().right <= innerWidth;
    }));
    await capture("activity-work-header");
    const detail = highlighted.locator(".records-detail-button,.records-row:has(.records-detail-caret)").first();
    await detail.click();
    check(name + " the chevron opens entry evidence", await page.getByRole("dialog").count() > 0 || await detail.getAttribute("aria-expanded") === "true" || await page.locator(".agent-panel").isVisible());
    if (new URL(page.url()).searchParams.has("preview")) await page.goBack();
    const agent = page.locator(".agent-panel");
    if (await agent.isVisible()) await agent.locator(".personal-agent-actions .btn").last().click();
    await selectScope("workspace");
    await unassigned.waitFor();
    check(name + " wider workspace scope includes the unassigned record", parseFocus().workspace === true);
    await activityPage.evaluate(node => node.closest(".product-page").scrollTo(0, 0));
    await capture("activity-workspace");
    await selectScope("all");
    check(name + " all-workspaces scope keeps the origin addressable", parseFocus().global === true && parseFocus().workItemId === receiptId);
    await activityPage.locator(".records-feed").waitFor();
    await activityPage.evaluate(node => node.closest(".product-page").scrollTo(0, 0));
    await capture("activity-all");
    await page.goBack();
    await unassigned.waitFor();
    await page.goBack();
    await highlighted.waitFor();
    check(name + " Back restores the bookmarked work focus", page.url() === itemScopeUrl);
    await page.goForward();
    await unassigned.waitFor();
    await activityPage.locator(".personal-history-scope a").last().click();
    const receiptPage = page.locator(".personal-receipt-page .receipt-paper");
    await receiptPage.waitFor();
    check(name + " the path opens the same receipt as a page", parseFocus().workItemId === receiptId
      && await receiptPage.locator(".personal-work-goal-text").textContent() === receiptGoal);
    check(name + " receipt page paper has readable contrast", await checkPaperContrast(receiptPage));
    await capture("receipt-page");
    await receiptPage.locator(".receipt-row").first().click();
    await highlighted.waitFor();
    check(name + " the receipt page also links to the exact Activity entry", parseFocus().recordKey === initialKey);
    await go(legacyActivity);
    await unassigned.waitFor();
    check(name + " a legacy workspace tab URL opens workspace Activity", await activityPage.isVisible() && await page.locator(".personal-work-navigation").count() === 0);
    await go("&center=work&connection=local&context=supplier&fixture=receipt-activity");
    await workspaceActivity.click();
    await unassigned.waitFor();
    check(name + " the overview footer opens whole-workspace Activity", parseFocus().workspace === true);
    const unassignedDetail = unassigned.locator(".records-detail-button");
    await unassignedDetail.click();
    check(name + " workspace opening record opens its technical evidence", await unassignedDetail.getAttribute("aria-expanded") === "true"
      && await unassigned.locator(".activity-recorded-details").isVisible());
    await activityPage.locator(".personal-history-scope a").last().click();
    await workspaceActivity.waitFor();

    // A short receipt saves as an image whose text contrasts with its paper.
    await go("&center=work&connection=local&context=supplier&page=progress&fixture=receipt-short");
    await overview.locator(".receipt-directory-row").first().click();
    const shortReceipt = page.getByRole("dialog").locator(".receipt-paper");
    await shortReceipt.locator(".receipt-list > li").first().waitFor();
    await shortReceipt.locator(".receipt-share > button").click();
    const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("menuitem").nth(1).click()]);
    const image = path.join(receiptsCaptures, `${name}-receipt-short-image.png`);
    await download.saveAs(image);
    check(name + " the short receipt saves as an image", (await fs.stat(image)).size > 0);
    // Below the header, the ink of every line contrasts with the paper whatever theme the page shows.
    // Pixel rows mostly covered are the dashed rules, which are not text.
    const inkContrast = await page.evaluate(async source => {
      const bitmap = await createImageBitmap(await (await fetch(source)).blob());
      const canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
      const pen = canvas.getContext("2d");
      pen.drawImage(bitmap, 0, 0);
      const { data, width, height } = pen.getImageData(0, 0, bitmap.width, bitmap.height);
      const luminance = (r, g, b) => [r, g, b].map(value => value / 255)
        .map(value => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
        .reduce((total, value, index) => total + value * [0.2126, 0.7152, 0.0722][index], 0);
      const paper = luminance(data[0], data[1], data[2]);
      const ratio = (a, b) => (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      let best = 1;
      for (let y = Math.floor(height / 2); y < height; y++) {
        const row = [];
        for (let x = 0; x < width; x++) {
          const at = (y * width + x) * 4;
          if (data[at + 3] === 255 && (data[at] !== data[0] || data[at + 1] !== data[1] || data[at + 2] !== data[2])) row.push(ratio(paper, luminance(data[at], data[at + 1], data[at + 2])));
        }
        if (row.length < width * 0.4) best = Math.max(best, ...row);
      }
      return best;
    }, `data:image/png;base64,${(await fs.readFile(image)).toString("base64")}`);
    check(name + " the receipt image's text contrasts with its paper", inkContrast >= 4.5);
    await page.keyboard.press("Escape");

    await go("&fixture=unread-landing");
    await page.locator(".home-workspaces .layout-filter-toolbar [role=group] button").last().click();
    await page.locator(".home-workspaces .receipt-directory-results button").first().click();
    const preview = page.getByRole("dialog");
    await preview.waitFor();
    const layout = preview.locator(".dialog-view-switch button");
    if (width === 390) {
      check(name + " compact Home delivery preview hides the layout picker", !await layout.isVisible());
    } else {
      await checkChoiceList(page, layout, name + " Home delivery preview");
      await capture("home-preview-options");
    }
  } finally {
    await page.close();
  }
}

async function verifyPreviewLayoutSwitches() {
 const page = underObservationBackstop(await browser.newPage({ viewport: { width: 1440, height: 900 }, reducedMotion: "no-preference" }));
 try {
   await page.goto(base + globalActivity);
   await page.locator(resultRecord).filter({hasText:supplierResult}).click();
   const dialog = page.getByRole("dialog");
   const choose = async index => {
     await dialog.locator(".dialog-view-switch button").click();
     await page.getByRole("option").nth(index).click();
   };
   const contentInView = () => dialog.locator(".dialog-body").evaluate(node => {
     const box = node.getBoundingClientRect();
     return box.left >= 0 && box.right <= innerWidth && box.width > 0 && box.height > 0;
   });
   await choose(0);
   await dialog.locator(".dialog-head-controls > button").first().waitFor();
   await choose(2);
   await page.locator(".modal-surface--full").waitFor();
   check("Side to full keeps the preview on screen", await contentInView());
   await choose(0);
   await choose(1);
   await page.locator(".modal-surface--centred").waitFor();
   check("Side to centre keeps the preview on screen", await contentInView());
   await choose(2);
   await page.locator(".modal-surface--full").waitFor();
   check("Side to centre to full keeps the preview on screen", await contentInView());
 } finally {
   await page.close();
 }
}

async function verifyUnread(width) {
 const page=await browser.newPage({viewport:{width,height:width===1440?900:844},reducedMotion:"reduce",timezoneId:"Asia/Singapore",hasTouch:width===390});
 page.setDefaultTimeout(0);
 const fixtureTime=new Date(1793173200 * 1000);
 await page.clock.install({time:fixtureTime});await page.clock.setFixedTime(fixtureTime);
 page.on("pageerror",error=>errors.push(error.message));
 page.on("console",message=>{if(message.type()==="error")errors.push(message.text());});
 page.on("request",request=>{if(/^https?:/.test(request.url()))external.push(request.url());});
 const go=()=>page.goto(base+"?fixture=unread-landing");
 const capture=name=>page.screenshot({path:path.join(captures,`${width}-${name}.png`),animations:"disabled"});
 try {
 await go();
 if(width===390) {
   check(width+" collapsed navigation hides its labels",!await page.locator(".personal-product-sidebar").isVisible());
   await page.locator(".personal-product-navigation-toggle").click();
 }
 const unreadWorkspace=page.locator(".personal-workspace-label:has(> .unread-dot)").filter({hasText:"激活个人知识库与秘书能力"});
 const markedNavigation=page.locator(".personal-navigation-label:has(> .unread-dot)");
 await unreadWorkspace.waitFor();
 await markedNavigation.nth(2).waitFor();
 const markedLabels=unreadWorkspace.or(markedNavigation);
 check(width+" workspace and all three navigation names clear their unread dots",await markedLabels.evaluateAll(labels=>labels.length===4 && labels.every(label=>{
   const name=label.firstElementChild,dot=label.lastElementChild.getBoundingClientRect(),row=label.closest(".sidebar-row").getBoundingClientRect();
   return name.getBoundingClientRect().right<dot.left && dot.width>0 && dot.right<=row.right && getComputedStyle(name).textOverflow==="ellipsis" && (!label.classList.contains("personal-workspace-label") || name.scrollWidth>name.clientWidth);
 })));
 await capture("unread-sidebar");
 await unreadWorkspace.locator("..").click({button:"right"});
 await page.getByRole("menuitem",{name:"固定",exact:true}).click();
 await unreadWorkspace.waitFor();
 check(width+" pinned workspace name clears its unread dot",await unreadWorkspace.evaluate(label=>{
   const name=label.firstElementChild,dot=label.lastElementChild.getBoundingClientRect();
   return name.getBoundingClientRect().right<dot.left && dot.width>0 && name.scrollWidth>name.clientWidth;
 }));
 await unreadWorkspace.locator("..").click({button:"right"});
 await page.getByRole("menuitem",{name:"取消固定",exact:true}).click();

 const unreadRow=page.locator(homeRows).filter({hasText:"激活个人知识库与秘书能力"});
 const unreadMessages=unreadRow.locator(".receipt-directory-messages");
 const unreadFiles=unreadRow.getByRole("img",{name:"新交付未读"});
 const conversationViewport=page.locator(".agent-panel .agent-thread-viewport:visible");
 const newestMessage=page.locator('[data-chat-message-id="newest-unread"]');
 const jump=page.locator(".agent-jump-unread-button");
 const atNewest=async()=>{
   await newestMessage.waitFor();
   await page.waitForFunction(()=>{
     const viewport=document.querySelector(".agent-panel .agent-thread-viewport");
     return viewport.scrollHeight>viewport.clientHeight && Math.abs(viewport.scrollHeight-viewport.clientHeight-viewport.scrollTop)<=1;
   });
 };
 const unreadFilter=page.locator(".home-workspaces").getByRole("button",{name:/^未读 /});
 await go();
 await unreadFilter.click();
 await unreadFiles.first().waitFor();
 check(width+" Home shows both unread kinds on the same workspace",await unreadFiles.count()===2 && /3 条新消息.*第 1 项资料/.test(await unreadMessages.innerText()));
 check(width+" Home unread filter lists the active workspace",await page.locator(homeRows).count()===1);
 await page.locator(".home-workspaces").getByRole("searchbox").fill("九月采购");
 await page.locator(".home-workspaces").getByRole("checkbox").check();
 check(width+" archived workspaces appear only when included in search",await page.locator(homeRows).count()===1 && await page.locator(homeRows).filter({hasText:"九月采购复盘"}).count()===1);
 await page.locator(".home-workspaces").getByRole("searchbox").fill("");
 await capture("unread-home");
 await unreadRow.getByRole("button",{name:/^supplier-comparison.html/}).click();
 await page.getByRole("dialog").locator("iframe").waitFor();
 await page.keyboard.press("Escape");
 await unreadFiles.first().waitFor({state:"hidden"});
 check(width+" opening a delivery file leaves the workspace messages unread",await unreadMessages.isVisible() && await page.locator(homeRows).count()===1);

 await go();
 await unreadFilter.click();
 await unreadRow.locator(".receipt-directory-row").click();
 const divider=page.locator(".chat-flow-new-messages");
 await divider.waitFor();
 check(width+" Home opens conversation at the first unread message with the initial count",await divider.evaluate(node=>{
   const viewport=node.closest(".agent-thread-viewport").getBoundingClientRect(), box=node.getBoundingClientRect();
   return Number(node.textContent.trim().match(/^\d+/)?.[0])===3 && box.top>=viewport.top && box.bottom<=viewport.bottom
     && node.closest("[data-flow-item-key]").querySelector("[data-chat-message-id]").dataset.chatMessageId==="reply";
 }));
 check(width+" first-unread Home landing stays away from the bottom",await conversationViewport.evaluate(node=>node.scrollHeight-node.clientHeight-node.scrollTop>1));
 await capture("unread-jump");
 // Scroll with the wheel, as a reader does. A script write to scrollTop can be
 // realigned to the landing row by a slow frame before its scroll event, which
 // then reads as the page's own write and keeps the reader at the landing.
 await conversationViewport.hover();
 await page.mouse.wheel(0, await conversationViewport.evaluate(viewport=>viewport.scrollHeight));
 await atNewest();
 await page.waitForFunction(()=>window.fixtureSeenThrough.supplier==="newest-unread");
 if(width===390) await page.locator(".personal-product-navigation-toggle").click();
 await page.locator(".personal-sidebar").getByRole("button",{name:"首页",exact:true}).click();
 await unreadFilter.click();
 await unreadRow.waitFor();
 await unreadMessages.waitFor({state:"hidden"});
 check(width+" reading messages leaves delivery unread",await unreadFiles.count()===2 && await unreadMessages.count()===0);

 await go();
 if(width===390) await page.locator(".personal-product-navigation-toggle").click();
 await unreadWorkspace.locator("..").click();
 await divider.waitFor();
 check(width+" sidebar opens at the first unread reply",await divider.evaluate(node=>
   node.closest("[data-flow-item-key]").querySelector("[data-chat-message-id]").dataset.chatMessageId==="reply"));
 const conversation="?fixture=unread-landing&center=work&connection=local&context=supplier&page=conversation";
 await page.goto(base+conversation);
 await atNewest();
 check(width+" workspace conversation link opens the newest message with an unread jump",await jump.isVisible());
 await capture("unread-conversation");
 await jump.click();
 await divider.waitFor();
 check(width+" jumping from latest reveals the initial count and first unread reply",await divider.evaluate(node=>{
   const box=node.getBoundingClientRect(),viewport=node.closest(".agent-thread-viewport").getBoundingClientRect();
   return node.textContent.trim().startsWith("3") && box.top>=viewport.top && box.bottom<=viewport.bottom
     && node.closest("[data-flow-item-key]").querySelector("[data-chat-message-id]").dataset.chatMessageId==="reply";
 }));

 await page.goto(base+conversation+"&item="+encodeURIComponent(JSON.stringify({kind:"message",channelId:"operator",messageId:"older-unread"})));
 const olderMessage=page.locator('[data-chat-message-id="older-unread"].is-jump-target');
 await olderMessage.waitFor();
 check(width+" an exact older message link reveals and marks its message",await olderMessage.evaluate(node=>{
   const row=node.getBoundingClientRect(),viewport=node.closest(".agent-thread-viewport").getBoundingClientRect();
   return row.top>=viewport.top && row.bottom<=viewport.bottom;
 }));
 check(width+" older message stays away from the bottom",await conversationViewport.evaluate(node=>node.scrollHeight-node.clientHeight-node.scrollTop>1));

 } finally {
   await page.close();
 }
}
try {
 await verifyCredentialLayout();
 for (const [width,height] of [[390,844],[1440,900]]) {
   for (const locale of ["zh-CN","en"]) {
     await verifyWorkspaceHeader(width,height,locale);
     for (const theme of ["light","dark"]) {
       await verifyFirstConversation(width,height,locale,theme);
       await verifyHomeNow(width,height,locale,theme);
       await verifyReceipts(width,height,locale,theme);
     }
   }
 }
 for (const locale of ["zh-CN","en"]) {
   await verifyReceiptsBesideChat(locale);
   await verifyReceiptsBesideChat(locale, 390, 844);
   await verifyDiagnostics(1440, 900, locale);
   await verifyDiagnostics(390, 844, locale);
 }
 for(const width of [1440,1024,390]) {
 await verifyUnread(width);
 const page=await browser.newPage({viewport:{width,height:width===1440?900:844},reducedMotion:"reduce",timezoneId:"Asia/Singapore",hasTouch:width===390});
 page.setDefaultTimeout(0);
 const fixtureTime=new Date(1793173200 * 1000);
 await page.clock.install({time:fixtureTime});await page.clock.setFixedTime(fixtureTime);
 let sandboxProbe=false;
 const sandboxRefusal=message=>message.type()==="error" && (message.text().startsWith("Unsafe attempt to initiate navigation") && message.text().includes("allow-top-navigation") || message.text().startsWith("Blocked opening 'https://example.invalid/external'") && message.text().includes("allow-popups"));
 page.on("pageerror",error=>errors.push(error.message));page.on("console",msg=>{if(msg.type()==="error") { if(sandboxProbe && sandboxRefusal(msg))sandboxRefusals.push({width,message:msg.text()});else errors.push(msg.text()); }});page.on("request",request=>{if(/^https?:/.test(request.url()))external.push(request.url());});
 const go=async(query="")=>{await page.goto(base+query);await page.locator(".personal-product-content").waitFor({state:"attached"});await page.evaluate(()=>document.fonts.ready);await page.evaluate(()=>{document.querySelectorAll(".personal-product-content,.personal-product-workarea").forEach(element=>element.scrollTo(0,0));window.scrollTo(0,0);});};
 const closeAgent=async()=>{if(await page.locator(".agent-panel").count()>0)await page.locator(".agent-panel .personal-agent-actions .btn").last().click();await page.locator(".agent-panel").waitFor({state:"detached"});};
 // The narrow sheet covers part of the page it sits over.
 const center=async()=>{if(width===390)await closeAgent();};
 const showAgent=async()=>{if(await page.locator(".agent-panel").count()===0)await page.locator(".agent-panel-toggle").click();await page.locator(".agent-panel .task-chat-textarea").waitFor();};
 const chatTitle=()=>page.locator(".agent-panel .personal-agent-title").innerText();
 const capture=async(name)=>{await page.mouse.move(0,0);await page.screenshot({path:path.join(captures,`${width}-${name}.png`),animations:"disabled"});check(width+" "+name+" containment",await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));};
 if(width!==1024) {
   for(const colorScheme of ["light","dark"]) {
     await page.emulateMedia({colorScheme});
     for(const length of ["short","long"]) {
       const long=length==="long";
       const description=`${width} ${colorScheme} ${length} request`;
       await go("?center=work&connection=local&context=supplier&page=progress"+(long?"&fixture=long-decision":""));
       await showAgent();
       const card=page.locator(".agent-panel .chat-bubble--interaction").filter({has:page.getByRole("button",{name:"是",exact:true})});
       await card.scrollIntoViewIfNeeded();
       const form=card.locator("form");
       const actions=form.locator(".agent-ask-actions > button");
       check(description+" exposes one actionable row",await actions.evaluateAll(buttons=>buttons.length===2 && buttons.every(button=>{
         const rect=button.getBoundingClientRect();
         const hit=document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);
         return !button.disabled && (hit===button || button.contains(hit));
       }) && new Set(buttons.map(button=>button.getBoundingClientRect().top)).size===1));
       const body=card.locator(".agent-ask-request-prose");
       const height=await body.evaluate(node=>node.parentElement.clientHeight);
       const toggle=card.locator(".agent-ask-heading button[aria-expanded]");
       if(long) await toggle.waitFor();
       check(description+" only offers expansion for overflow",await toggle.count()===(long?1:0));
       check(description+" has one question",await card.locator(".agent-ask-title").count()===1);
       await capture(`request-${length}-${colorScheme}`);
       if(long) {
         await toggle.press("Enter");
         check(description+" expands in place",await toggle.getAttribute("aria-expanded")==="true" && await body.evaluate(node=>node.parentElement.clientHeight)>height);
         await toggle.press("Enter");
         check(description+" collapses in place",await toggle.getAttribute("aria-expanded")==="false" && await body.evaluate(node=>node.parentElement.clientHeight)===height);
       }
       const note=form.locator("summary");
       check(description+" starts with its note field closed",!await form.locator("textarea").isVisible());
       await note.press("Enter");
       await form.getByRole("textbox").fill("Keep the source links");
       await note.press("Enter");
       await note.press("Enter");
       check(description+" keeps the note draft without submitting",await form.getByRole("textbox").inputValue()==="Keep the source links" && !await actions.first().isDisabled());
     }
   }
   await page.emulateMedia({colorScheme:"light"});
   if(width===390) await closeAgent();
 }
 await go();await page.locator(homeBlockRows()).first().waitFor();
 if(width===390)await page.locator(".personal-product-navigation-toggle").click();
 const footer=page.locator(".personal-space-settings");const quota=page.locator(".personal-space-quota");const quotaDetails=page.locator(".personal-space-quota-details");
 await quota.waitFor();
 check(width+" the quota bar sits below the connection heading",await footer.evaluate(node=>{
   const heading=node.querySelector(".personal-space-heading").getBoundingClientRect();
   const bar=node.querySelector(".personal-space-quota").getBoundingClientRect();
   return bar.top>=heading.bottom && Math.abs(bar.left-heading.left)<=1 && Math.abs(bar.width-heading.width)<=1;
 }));
 check(width+" footer has one Settings action containing its quota",await page.locator(".personal-space button").count()===1 && await footer.locator(".personal-space-quota").count()===1 && await quota.locator(".capacity-meter").count()===1 && await page.locator(".personal-space-trigger,.personal-space-refresh").count()===0);
 await quota.hover();await quotaDetails.waitFor();
 check(width+" quota hover exposes details",await footer.getAttribute("aria-expanded")==="true");
 check(width+" quota details retain every real window and reset",await quotaDetails.locator(".personal-space-quota-window").count()===2 && /62%/.test(await quotaDetails.innerText()) && /25%/.test(await quotaDetails.innerText()) && (await quotaDetails.locator(".personal-space-quota-window > p").allInnerTexts()).every(text=>/重置$/.test(text) && !/[A-Za-z]/.test(text)));
 check(width+" quota bar and visible percentage use the first provider window",await quota.locator('[role="meter"]').getAttribute("aria-valuenow")==="62" && await footer.locator(".personal-space-percent").innerText()==="62%");
 const quotaBox=await quota.boundingBox(),detailsBox=await quotaDetails.boundingBox();
 await page.mouse.move(quotaBox.x+quotaBox.width/2,quotaBox.y+1);
 await page.mouse.move(detailsBox.x+detailsBox.width/2,detailsBox.y+detailsBox.height-1,{steps:8});
 // Advance the in-page clock past the hover-close grace period.
 await page.clock.fastForward(250);
 check(width+" quota pointer bridge retains details over the surface padding",await quotaDetails.isVisible());
 {const [pop,card]=await Promise.all([quotaDetails.boundingBox(),footer.boundingBox()]);check(width+" quota details share the card's left and right edges",Math.abs(pop.x-card.x)<1 && Math.abs(pop.width-card.width)<1);}
 await page.screenshot({path:path.join(captures,`${width}-quota-hover.png`),animations:"disabled"});
 await page.mouse.move(0,0);await footer.focus();await quotaDetails.waitFor();
 check(width+" quota keyboard focus exposes details",await footer.getAttribute("aria-expanded")==="true");
 await capture("quota-focus");
 await page.keyboard.press("Escape");await quotaDetails.waitFor({state:"hidden"});
 if(width===390) {
   const navigationToggle=page.locator(".personal-product-navigation-toggle");
   check(width+" quota Escape preserves its navigation drawer and opener focus",await navigationToggle.getAttribute("aria-expanded")==="true" && await footer.evaluate(node=>node===document.activeElement));
   await page.keyboard.press("Escape");
   check(width+" second Escape dismisses navigation and restores its visible toggle",await navigationToggle.getAttribute("aria-expanded")==="false" && await navigationToggle.evaluate(node=>node===document.activeElement));
   await navigationToggle.click();
 }
 if(width===390)await quota.tap();else await quota.click();
 await page.locator(".settings-layout").waitFor();
 check(width+" first quota activation directly opens Settings",new URL(page.url()).searchParams.get("center")==="settings" && !await quotaDetails.isVisible());
 await go("?fixture=quota-unknown");await page.locator(homeBlockRows()).first().waitFor();
 if(width===390)await page.locator(".personal-product-navigation-toggle").click();
 await quota.locator('[role="img"]').waitFor();
 check(width+" unknown primary quota stays neutral without borrowing another window",await quota.locator('[role="meter"]').count()===0 && await quota.locator('[role="img"]').count()===1 && await footer.locator(".personal-space-percent").count()===0);
 await footer.focus();await quotaDetails.waitFor();
 check(width+" unknown primary retains the other actual window detail",await quotaDetails.locator(".personal-space-quota-window").count()===2 && /25%/.test(await quotaDetails.innerText()));
 await go("?fixture=quota-retained-failure");await page.locator(homeBlockRows()).first().waitFor();
 if(width===390)await page.locator(".personal-product-navigation-toggle").click();
 await quota.locator('[role="meter"]').waitFor();
 await page.evaluate(()=>window.dispatchEvent(new Event("fixture:arm-quota-refresh-failure")));
 await page.evaluate(()=>window.dispatchEvent(new Event("visibilitychange")));
 await footer.focus();await quotaDetails.waitFor();
 await quotaDetails.locator('[role="status"]').waitFor();
 check(width+" failed quota refresh retains the same connection windows",await quotaDetails.locator(".personal-space-quota-window").count()===2 && await quota.locator('[role="meter"]').getAttribute("aria-valuenow")==="62" && await quotaDetails.locator('[role="status"]').count()===1);
 const home=page.locator(".home-workspaces");
 const homeDecision=home.locator(".personal-inline-decision");
 const pager=home.locator(".pending-decision-controls");
 const nextDecision=pager.getByRole("button",{name:"下一个决定"});
 await go("?fixture=cross-workspace-decisions");await homeDecision.getByRole("button",{name:"是",exact:true}).waitFor();
 // A failed workspace waits for the person beside the decisions, without a form to expand.
 const waitingBlock = page.locator(homeBlockRows("waiting"));
 const waiting = waitingBlock.filter({has:page.locator(".home-waiting-row")});
 check(width+" Home lists the failed workspace among those waiting for the person",await waitingBlock.filter({hasNot:page.locator(".home-waiting-row")}).locator(".subject-row-copy strong").allInnerTexts().then(titles=>titles.length===1 && titles[0]==="月度报告"));
 check(width+" Home expands the first of two waiting workspaces",await waiting.count()===2 && await homeDecision.count()===1
   && await waiting.first().locator("[aria-expanded=true]").count()===1);
 await waiting.last().locator("[aria-expanded=false]").click();
 await waiting.last().locator(".personal-inline-decision").waitFor();
 check(width+" expanding a waiting workspace opens its form in place",await homeDecision.count()===1 && await waiting.last().locator("[aria-expanded=true]").count()===1);
 await go(); await home.locator("[data-home-block]").first().waitFor();
 await home.getByRole("searchbox").fill("每周研究");
 check(width+" Home search leaves only the matching workspace row",await page.locator(homeRows).count()===1 && await workTitle(page.locator(homeRows)).innerText()==="每周研究整理");
 await home.getByRole("button",{name:"清除搜索"}).click();
 await home.getByRole("button",{name:/^等你 /}).click();
 check(width+" Home status filter leaves the workspaces awaiting a decision or a look at what failed",await workTitle(page.locator(homeRows)).allInnerTexts().then(titles=>titles.sort().join("|")===["供应商价格比较","月度报告"].sort().join("|")));
 await home.getByRole("button",{name:/^全部 /}).click();
 await home.evaluate(node=>node.closest(".product-page").scrollTop=0);
 await capture("home");

 await homeDecision.first().scrollIntoViewIfNeeded();
 check(width+" first confirmation directly visible",await page.locator(".personal-inline-decision").first().getByRole("button",{name:"是",exact:true}).evaluate(button=>{const rect=button.getBoundingClientRect();const hit=document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);return rect.top>=0 && rect.bottom<=innerHeight && (hit===button || button.contains(hit));}));
 await page.locator(".personal-inline-decision").first().getByRole("button",{name:"是",exact:true}).click({trial:true});
 await page.locator(".personal-inline-decision").first().getByRole("button",{name:"否",exact:true}).click({trial:true});
 await nextDecision.click();await page.getByRole("radio",{name:"成本最低",exact:true}).waitFor();check(width+" choice rows provide usable hit targets",await page.locator(".personal-inline-decision input[type=radio]").evaluateAll((nodes,minimum)=>nodes.every(node=>node.closest("label").getBoundingClientRect().height>=minimum),width===390?44:40));
 const customInput=page.locator(".personal-inline-decision .interaction-note--choice");
 await customInput.locator("summary").click();
 check(width+" custom input and submission share the expanded card",await customInput.evaluate(card=>{
   const summary=card.querySelector("summary"), input=card.querySelector("textarea"), submit=card.querySelector("button");
   return card.open && input.getAttribute("aria-label") && input.placeholder && !card.querySelector("label") && Math.abs(input.getBoundingClientRect().left-summary.getBoundingClientRect().left-parseFloat(getComputedStyle(summary).paddingLeft))<=1 && submit.getBoundingClientRect().bottom<=card.getBoundingClientRect().bottom;
 }));
 await customInput.locator("summary").click();
 await page.getByRole("radio",{name:"成本最低",exact:true}).check();await page.getByRole("button",{name:"提交",exact:true}).click({trial:true});
 check(width+" opening another request closes the previous form",await page.locator(".personal-home .personal-inline-decision").count()===1);
 await page.locator(".personal-product-content").evaluate(node=>node.scrollTo(0,0));
 if(width===390)await page.locator(".personal-product-navigation-toggle").click();
 const workspaceOverview=page.locator(".personal-workspace-overview");
 check(width+" workspace heading and create action stay on one line",await workspaceOverview.evaluate(node=>{const heading=node.parentElement,box=heading.getBoundingClientRect(),children=[...heading.children].map(child=>child.getBoundingClientRect());return box.height<=44 && children.every(child=>child.left>=box.left-0.5 && child.right<=box.right+0.5 && child.top>=box.top-0.5 && child.bottom<=box.bottom+0.5);}));
 await workspaceOverview.click();await page.locator(".personal-directory-filters").waitFor();
 check(width+" workspace heading opens the canonical ownerless directory",new URL(page.url()).searchParams.get("center")==="work" && !new URL(page.url()).searchParams.has("context"));
 await page.locator(".personal-directory-filters").getByRole("button",{name:/^已归档/}).click();
 await page.locator('.personal-work-directory [data-context-id="archive"]').waitFor();
 await page.locator('.personal-work-directory [data-context-id="reclaimed"]').waitFor();
 check(width+" archived directory renders the person's archive and the workspace Perdura reclaimed",await page.locator(".personal-work-directory .personal-work-card").count()===2 && await page.locator('.personal-work-directory [data-context-id="archive"] h2').innerText()==="九月采购复盘" && await page.locator('.personal-work-directory [data-context-id="reclaimed"] h2').innerText()==="八月发票归档");
 await capture("archived-directory");
 const reads=()=>page.evaluate(()=>window.fixtureActivityReads);
 const receiptReads=()=>page.evaluate(()=>window.fixtureReceiptReads);
 const receipts=page.locator(".personal-global-results");
 const period=receipts.locator(".briefing-date-trigger");
 const periodFigures=receipts.locator(".work-figures--period");
 const choosePreset=async name=>{await period.click();await page.locator(".briefing-calendar-presets").getByRole("button",{name,exact:true}).click();};
 const chooseDay=async date=>{await period.click();await page.locator(".briefing-calendar-mode").getByRole("button",{name:"单日",exact:true}).click();await page.locator(`[data-date="${date}"]`).click();await page.locator(".briefing-calendar footer").getByRole("button",{name:"应用",exact:true}).click();};
 await go("?fixture=receipt-history&center=receipts");await periodFigures.getByRole("link").first().waitFor();
 await receipts.locator(".receipt-directory-row").first().waitFor();
 const initialReads=(await receiptReads()).filter(read=>read.since!==null);
 const initialPeriod=initialReads.find(read=>read.contextId===null && read.days.length===0 && read.until-read.since===86400);
 check(width+" initial receipt rows and totals use the same bounded day",initialPeriod!==undefined && initialReads.some(read=>read.contextId==="supplier" && !read.includeOpen && read.since===initialPeriod.since && read.until===initialPeriod.until) && initialReads.every(read=>read.since<read.until));
 check(width+" initial calendar control identifies one day",(await period.innerText()).trim()==="今天");
 check(width+" Receipts shows duration, CodeRun count and priced cost for the selected day",await periodFigures.locator("dd").evaluateAll((cells, cost) =>
   cells.length===5 && cells[0].textContent.match(/\d+/g)?.join(":")==="1:20" && Number(cells[1].textContent)===4 && cells[2].firstChild.textContent===cost,
   new Intl.NumberFormat("zh-CN",{style:"currency",currency:"USD"}).format(0.08)));
 check(width+" today's Receipts shows active work and excludes older receipts",await receipts.getByRole("button",{name:/计算到货总成本并检查异常项/}).count()===1 && await receipts.getByText("Spring forecast",{exact:true}).count()===0);
 await choosePreset("最近7天");await receipts.getByText("Spring forecast",{exact:true}).waitFor();
 await page.waitForFunction(()=>window.fixtureReceiptReads.some(read=>read.contextId===null && read.until-read.since===7*86400 && read.days.length===0));
 check(width+" week queries both rows and totals for the same interval",(await receiptReads()).some(read=>read.contextId==="supplier" && !read.includeOpen && read.until-read.since===7*86400));
 check(width+" calendar control identifies both range bounds",(await period.innerText()).trim()==="最近7天" && new URL(page.url()).searchParams.get("from")==="2026-10-22" && new URL(page.url()).searchParams.get("through")==="2026-10-28");
 await capture("receipts-week");
 await period.click();await page.getByRole("button",{name:"日期范围",exact:true}).click();
 await page.locator('[data-date="2026-10-28"][data-has-records="true"]').waitFor();
 check(width+" calendar marks days with recorded facts",await page.locator('[data-date="2026-10-25"][data-has-records="true"]').count()===1 && await page.locator('[data-date="2026-10-27"][data-has-records="true"]').count()===0);
 await page.getByRole("button",{name:"上个月",exact:true}).click();
 check(width+" month navigation retains its button focus",await page.getByRole("button",{name:"上个月",exact:true}).evaluate(node=>node===document.activeElement));
 await page.keyboard.press("Tab");await page.keyboard.press("Tab");
 check(width+" keyboard enters the displayed calendar month",await page.evaluate(()=>document.activeElement.getAttribute("data-date")==="2026-09-01"));
 const periodRequests=async()=> (await receiptReads()).filter(read=>!read.days?.length);
 const beforeRangeReads=(await periodRequests()).length;
 await page.locator('[data-date="2026-09-27"]').click();
 check(width+" incomplete range cannot apply",await page.locator(".briefing-calendar footer").getByRole("button",{name:"应用",exact:true}).isDisabled());
 await page.getByRole("button",{name:"下个月",exact:true}).click();await page.locator('[data-date="2026-10-02"]').click();
 check(width+" cross-month range stays a draft until Apply",(await periodRequests()).length===beforeRangeReads);
 await page.locator(".briefing-calendar footer").getByRole("button",{name:"应用",exact:true}).click();
 const rangeUrl=new URL(page.url());
 check(width+" cross-month selection retains both chosen bounds",(await period.innerText()).includes("2026-09-27 – 2026-10-02") && rangeUrl.searchParams.get("from")==="2026-09-27" && rangeUrl.searchParams.get("through")==="2026-10-02");
 await choosePreset("最近7天");await receipts.getByText("Spring forecast",{exact:true}).waitFor();
 const currentFigures=await periodFigures.textContent();
 await chooseDay("2026-10-27");await receipts.locator(".surface-empty-state").waitFor();
 check(width+" earlier date excludes later work and recorded facts",await periodFigures.locator("dd").count()===5 && await receipts.locator(".receipt-directory-row").count()===0);await capture("dated-empty");
 await choosePreset("最近7天");await receipts.getByText("Spring forecast",{exact:true}).waitFor();
 check(width+" restoring the week restores its summary",await periodFigures.textContent()===currentFigures);
 await go("?fixture=receipt-history&center=briefing&from=2026-10-22&through=2026-10-28");
 await receipts.getByText("Spring forecast",{exact:true}).waitFor();
 check(width+" a saved briefing link opens Receipts with its original bounds",(await period.innerText()).trim()==="最近7天" && await receipts.locator(".work-figure").count()===5);

 await go("?center=work&connection=local&context=website&page=progress");
 const website=page.locator(".workspace-overview");
 await website.locator(".receipt-directory-row").filter({hasText:"完成官网文案更新"}).waitFor();
 check(width+" another workspace's Overview only shows its own work and requests",await website.locator(".receipt-directory-row").count()===1 && await website.locator(".personal-inline-decision").count()===0);await capture("other-workspace");

 // Ordinary requests ask no boundary approval.
 await go("?fixture=permissions-off");await pager.getByText("1 / 2").waitFor();
 await page.locator(".personal-inline-decision").first().getByRole("button",{name:"是",exact:true}).click();await homeDecision.getByRole("radio",{name:"成本最低",exact:true}).waitFor();
 await page.locator(".personal-inline-decision").getByRole("radio",{name:"成本最低",exact:true}).check();await page.locator(".personal-inline-decision").getByRole("button",{name:"提交",exact:true}).click();await page.waitForFunction(()=>document.querySelectorAll(".personal-inline-decision").length===0);
 check(width+" ordinary requests ask no boundary approval",await page.locator(".personal-inline-decision").count()===0 && await page.locator(".approval-scope").count()===0);
 // Requests crossing a boundary state the directory and plugin they address.
 await go();await pager.getByText("1 / 4").waitFor();
 await page.locator(".personal-inline-decision").first().getByRole("button",{name:"是",exact:true}).click();
 await page.locator(".personal-inline-decision").getByRole("radio",{name:"成本最低",exact:true}).check();await page.locator(".personal-inline-decision").getByRole("button",{name:"提交",exact:true}).click();
 const approval=page.locator(".personal-home .personal-inline-decision").filter({hasText:"/fixture/inbox/supplier-quotes"});await approval.waitFor();check(width+" answering advances to the next request and updates the pending total",await pager.getByRole("status").innerText()==="1 / 2" && await homeDecision.count()===1);
 check(width+" approval card states the directory object it decides",(await approval.locator(".approval-scope").innerText()).includes("/fixture/inbox/supplier-quotes"));
 await approval.scrollIntoViewIfNeeded();await capture("approval");
 await approval.getByRole("button",{name:"允许一次",exact:true}).click();const pluginApproval=page.locator(".personal-home .personal-inline-decision").filter({hasText:"记录供应商报价的变化"});await pluginApproval.waitFor();
 const pluginText=await pluginApproval.innerText();const pluginTitle=await page.locator(".personal-home").innerText();
 check(width+" plugin approval names the plugin and what it is without its binding, package name or context",pluginTitle.includes("Quote Tracker") && pluginText.includes("记录供应商报价的变化") && await pluginApproval.locator(".approval-scope").count()===0 && !pluginText.includes("插件绑定") && !pluginText.includes("quote-tracker · supplier"));
 await pluginApproval.scrollIntoViewIfNeeded();await capture("plugin-approval");

 await pluginApproval.getByRole("button",{name:"允许一次",exact:true}).click();await page.waitForFunction(()=>document.querySelectorAll(".personal-inline-decision").length===0);check(width+" inline responses update attention",await page.locator(".personal-inline-decision").count()===0 && await home.locator('[data-home-block="waiting"] .home-waiting-row').count()===0 && await home.getByRole("button",{name:"等你 1",exact:true}).isVisible());
 await showAgent();await page.locator(".agent-panel .task-chat-textarea").fill("Keep my personal draft");
 const besideMain=await page.locator(".personal-product-main").boundingBox(),docked=await page.locator(".agent-panel").boundingBox();
 if(width===390)check(width+" mobile chat is a bottom sheet over the page",docked.x===0 && Math.round(docked.width)===390 && Math.round(docked.y+docked.height)===844);
 else check(width+" desktop chat docks beside the page",docked.x>=besideMain.x+besideMain.width-1);
 check(width+" Home chat talks to Perdura",await chatTitle()==="Perdura");
 await page.locator(".task-chat-file-input").setInputFiles({name:"synthetic-pixel.png",mimeType:"image/png",buffer:Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jF9sAAAAASUVORK5CYII=","base64")});
 await page.locator(".chat-composer-attachment-preview").click();await page.locator(".task-chat-preview-modal").waitFor();await page.keyboard.press("Escape");
 check(width+" Escape closes only child AppDialog",await page.locator(".task-chat-preview-modal").count()===0 && await page.locator(".agent-panel").isVisible());
 await page.locator(".chat-composer-attachment-remove").click();
 await closeAgent();
 check(width+" closing the chat returns focus to its toggle",await page.locator(".agent-panel-toggle").evaluate(node=>node===document.activeElement));
 await showAgent();check(width+" close and reopen retain exact draft",await page.locator(".agent-panel .task-chat-textarea").inputValue()==="Keep my personal draft");
 await closeAgent();
 if(width===390)await page.locator(".personal-product-navigation-toggle").click();await page.locator(".personal-sidebar").getByRole("button",{name:/^供应商价格比较/}).click();
 check(width+" ordinary workspace is selected",await page.locator(".personal-sidebar").getByRole("button",{name:/^供应商价格比较/}).getAttribute("aria-current")==="true");
 await showAgent();
 check(width+" workspace chat talks to that workspace's Agent",await chatTitle()==="供应商价格比较");
 if(width!==390) check(width+" workspace and conversation titles align at the top",await page.locator(".agent-panel .personal-agent-title").evaluate(title=>Math.abs(title.getBoundingClientRect().top-document.querySelector(".page-head-title").getBoundingClientRect().top)<=3));
 await page.locator(".agent-panel .task-chat-textarea").fill("Keep my supplier draft");
 await page.locator(".agent-panel .personal-agent-selector").click();check(width+" the title lists both Agents with the workspace's marked",JSON.stringify(await page.locator("[role=menu] [role=menuitemradio]").evaluateAll(nodes=>nodes.map(node=>[node.textContent,node.getAttribute("aria-checked")])))===JSON.stringify([["Perdura","false"],["供应商价格比较","true"]]));await page.locator("[role=menu] [role=menuitemradio]").filter({hasText:"Perdura"}).click();await page.waitForFunction(()=>document.querySelector(".agent-panel .personal-agent-title")?.textContent==="Perdura");
 check(width+" choosing the Personal Agent shows its draft",await page.locator(".agent-panel .task-chat-textarea").inputValue()==="Keep my personal draft");
 await page.locator(".agent-panel .personal-agent-selector").click();await page.locator("[role=menu] [role=menuitemradio]").filter({hasText:"供应商价格比较"}).click();await page.waitForFunction(()=>document.querySelector(".agent-panel .personal-agent-title")?.textContent==="供应商价格比较");
 check(width+" switching back restores the workspace draft",await page.locator(".agent-panel .task-chat-textarea").inputValue()==="Keep my supplier draft");
 await page.locator(".agent-panel .chat-bubble--interaction").first().waitFor();await page.locator(".agent-panel details").evaluateAll(nodes=>nodes.forEach(node=>{node.open=true;}));await page.getByText("成本最低",{exact:true}).last().waitFor();check(width+" resolved replies are human readable",!/[{}]|choose_one|confirmation/.test(await page.locator(".agent-panel .personal-agent-conversation").innerText()));await capture("resolved-conversation");

 await closeAgent();
 const supplierOverview="?center=work&connection=local&context=supplier&page=progress";
 const supplierActivity="?center=work&connection=local&context=supplier&page=records";
 const overview=page.locator(".workspace-overview");
 const workRows=page.locator(overviewRows);
 const activeReceipt=workRows.filter({hasText:planGoal}).locator(".receipt-directory-row");
 await go(supplierOverview);await center();await activeReceipt.waitFor();
 check(width+" Overview keeps a pending decision above the workspace's own work",await overview.locator(".personal-inline-decision").count()===1 && await overview.locator(".pending-decision-controls").getByRole("status").innerText()==="1 / 4" && await overview.getByRole("button",{name:"来自「"+planGoal+"」"}).isVisible());
 check(width+" Overview puts work needing a decision before completed work",await workTitle(workRows.first()).innerText()===planGoal && await workRows.count()===30);await capture("overview");
 check(width+" Overview shows the delivered files on their owning work row",await workRows.filter({hasText:"整理报价对比初稿"}).getByRole("button",{name:/^supplier-comparison.html/}).count()===1);await capture("workspace-deliveries");
 const workDestinations=await page.locator(".personal-work-navigation button").count();
 await overview.getByRole("button",{name:"来自「"+planGoal+"」"}).click();
 await page.locator(".receipt-paper .receipt-title").waitFor();
 const workPreview=JSON.parse(new URL(page.url()).searchParams.get("preview"));
 check(width+" Overview decision source opens the exact owned receipt",workPreview.target.contextId==="supplier" && workPreview.focus.workItemId==="supplier-plan-12" && await page.locator(".receipt-paper").getByText(planGoal,{exact:true}).isVisible());
 await page.keyboard.press("Escape");await page.locator(".receipt-sheet").waitFor({state:"hidden"});

 const planRecord=page.locator('.records-row[data-kind="work_change"]').filter({hasText:planGoal});
 await go(supplierActivity);await center();await planRecord.click();
 await page.getByRole("dialog").getByText(planGoal,{exact:true}).waitFor();
 const planPreview=JSON.parse(new URL(page.url()).searchParams.get("preview"));
 check(width+" Activity plan change opens exact owned detail",await page.getByRole("dialog").getByText(planGoal,{exact:true}).count()===1 && new URL(page.url()).searchParams.get("context")==="supplier" && planPreview.focus.workItemId==="supplier-plan-12" && planPreview.target.contextId==="supplier");
 const planCodeRun=page.getByRole("dialog").getByRole("button",{name:/计算到货/});
 await planCodeRun.waitFor();check(width+" plan no raw evidence",await page.locator('[role="dialog"] pre,[role="dialog"] details').count()===0);await capture("plan");
 await planCodeRun.click();await page.locator(".code-run-detail .code-block").first().waitFor();await capture("code_run");

 await go(supplierActivity);await center();await page.locator(".records-feed").waitFor();
 await page.locator(".records-type").last().click();
 const runRow = page.locator(".records-run").first();
 const runOrigin = page.url();
 await runRow.click();
 const runDialog = page.getByRole("dialog");
 await runDialog.locator(".work-run").waitFor();
 check(width+" Run preview keeps Activity in place", await page.locator(".records-feed").isVisible() && new URL(page.url()).searchParams.get("run") === null);
 await page.keyboard.press("Escape");
 await runDialog.waitFor({ state: "hidden" });
 check(width+" dismissing the Run preview returns to Activity and its opener", page.url() === runOrigin && await runRow.evaluate(node => document.activeElement === node));
 await runRow.click();
 await runDialog.locator(".dialog-head-actions button").click();
 await page.locator(".product-page .work-run").waitFor();
 await page.locator(".personal-location-crumb").last().click();
 await runDialog.locator(".work-run").waitFor();
 check(width+" the Run breadcrumb returns to the originating preview", new URL(page.url()).searchParams.get("run") === null);
 await page.goBack();
 await runDialog.waitFor({ state: "hidden" });
 check(width+" browser Back returns from the preview to Activity", page.url() === runOrigin);

 await page.locator(".records-type").first().click();await page.locator(".records-row[data-kind=creation]").waitFor();
 check(width+" workspace Activity starts at newest with one page wheel",await page.locator(".product-page").evaluate(node=>node.scrollTop===0 && [...node.querySelectorAll("*")].every(child=>!(/auto|scroll/.test(getComputedStyle(child).overflowY) && child.scrollHeight>child.clientHeight+1))));
 const activityTimes=await page.locator(".records-entry > .records-row > time").evaluateAll(nodes=>nodes.map(node=>Date.parse(node.getAttribute("datetime"))));
 check(width+" activity presentation is newest first",activityTimes.length>1 && activityTimes.every((at,index)=>index===0 || at<=activityTimes[index-1]));
 check(width+" normal Activity reaches a recorded creation anchor",await page.locator('.records-row[data-kind="creation"]').count()===1 && await page.locator('.records-more[data-exhausted="true"]').count()===1);
 await capture("history");
 const feedBox=await page.locator(".records-feed").boundingBox();await page.mouse.move(feedBox.x+feedBox.width/2,Math.min(feedBox.y+40,700));await page.mouse.wheel(0,400);
 await page.locator(".records-latest-button").waitFor();await page.locator(".records-latest-button").click();
 check(width+" explicit Latest returns to the top without opening the Agent",await page.locator(".product-page").evaluate(node=>node.scrollTop===0) && await page.locator(".agent-panel").count()===0);
 await go("?center=receipts");await periodFigures.getByRole("link").nth(1).click();
 await page.locator(".personal-global-activity .records-feed").waitFor();
 check(width+" Receipts opens Activity at the top",await page.locator(".product-page").evaluate(node=>node.scrollTop===0));
 const decisionsFocus=JSON.parse(new URL(page.url()).searchParams.get("item"));
 check(width+" Receipts decision link carries the date and decision filter",decisionsFocus.filter==="decisions" && decisionsFocus.dates.from==="2026-10-28" && decisionsFocus.dates.through==="2026-10-28" && await page.locator(".records-row").evaluateAll(rows=>rows.length>0 && rows.every(row=>row.dataset.kind.startsWith("interaction_"))));
 await page.locator(".personal-activity-nav button").last().click();await page.locator(".records-feed").waitFor();
 check(width+" global All activity starts at newest",await page.locator(".product-page").evaluate(node=>node.scrollTop===0));
 const globalTimes=await page.locator(".records-entry > .records-row > time").evaluateAll(nodes=>nodes.map(node=>Date.parse(node.getAttribute("datetime"))));
 check(width+" global activity shares newest-first browsing",globalTimes.length>1 && globalTimes.every((at,index)=>index===0 || at<=globalTimes[index-1]));await capture("global-activity");
 const activityCodeRun=page.locator('.personal-global-activity .records-row[data-kind="code_run"]').first();
 check(width+" CodeRuns remain directly selectable in Activity",await activityCodeRun.isVisible());
 // Centering an offscreen CodeRun near the top can reset the page to zero.
 await activityCodeRun.evaluate(node=>node.scrollIntoView({block:"start",behavior:"instant"}));
 const activityOrigin=page.url(),activityScroll=await page.locator(".personal-global-activity").evaluate(node=>node.closest(".product-page").scrollTop);
 check(width+" evidence test starts from a nonzero global reading position",activityScroll>0);
 const activityOpener=await activityCodeRun.elementHandle();
 await activityCodeRun.click();await page.getByRole("dialog").locator(".code-run-detail .code-block").first().waitFor();
 const activityPreview=JSON.parse(new URL(page.url()).searchParams.get("preview"));
 check(width+" exact CodeRun evidence opens above its global Activity origin",new URL(page.url()).searchParams.get("center")==="history" && activityPreview.target.contextId==="supplier" && activityPreview.target.inferenceId==="supplier-run-1" && activityPreview.focus.kind==="code_run" && activityPreview.focus.codeRunId==="code-run-3");await capture("activity-code-run-preview");
 await page.keyboard.press("Escape");await page.getByRole("dialog").waitFor({state:"hidden"});
 check(width+" closing CodeRun preserves Activity scope, filters, reading position and focus",page.url()===activityOrigin && Math.abs(await page.locator(".personal-global-activity").evaluate(node=>node.closest(".product-page").scrollTop)-activityScroll)<=1 && await activityOpener.evaluate(node=>node===document.activeElement));
 await activityCodeRun.click();await page.getByRole("dialog").waitFor();await page.goBack();await page.getByRole("dialog").waitFor({state:"hidden"});
 check(width+" browser Back closes evidence without reentering Activity",page.url()===activityOrigin && Math.abs(await page.locator(".personal-global-activity").evaluate(node=>node.closest(".product-page").scrollTop)-activityScroll)<=1);
 await page.goForward();await page.getByRole("dialog").locator(".code-run-detail").waitFor();await page.keyboard.press("Escape");await page.getByRole("dialog").waitFor({state:"hidden"});

 const directCodeRun="?center=work&connection=local&context=supplier&run=supplier-run-1&page=records&item="+encodeURIComponent(JSON.stringify({kind:"code_run",codeRunId:"code-run-3"}));
 await go(directCodeRun);await page.locator(".code-run-detail .code-block").first().waitFor();
 await page.keyboard.press("Escape");await page.getByRole("dialog").waitFor({state:"hidden"});
 check(width+" closing a directly addressed CodeRun stays in its workspace",new URL(page.url()).searchParams.get("context")==="supplier" && await page.locator(".code-run-detail").count()===0);
 if(width===390)await page.locator(".personal-product-navigation-toggle").click();
 await page.locator(".personal-space-settings").click();await page.locator(".settings-layout").waitFor();
 check(width+" global Settings after a direct CodeRun carries no owner detail or preview",new URL(page.url()).searchParams.get("center")==="settings" && !new URL(page.url()).searchParams.has("preview") && !new URL(page.url()).searchParams.has("item") && await page.locator(".code-run-detail").count()===0);
 await go(directCodeRun);await page.locator(".code-run-detail .code-block").first().waitFor();
 await page.keyboard.press("Control+k");await page.locator(".personal-search").waitFor();
 check(width+" direct CodeRun search shortcut opens Search without converting its body detail to preview",!new URL(page.url()).searchParams.has("preview") && await page.locator(".personal-search").count()===1);
 await page.keyboard.press("Escape");await page.locator(".personal-search").waitFor({state:"hidden"});
 await go(supplierActivity);await center();const submittedResult=page.locator(resultRecord).filter({hasText:supplierResult});await submittedResult.waitFor();await capture("results");await submittedResult.click();await page.getByRole("dialog").waitFor();await capture("result-detail");
 await go("?center=work&connection=local&context=supplier&page=files");await page.locator(".files-browser-row").first().waitFor();
 check(width+" file directory and document rows",await page.locator(".files-browser-row").count()===2);
 check(width+" folder and file icons share neutral color",await page.locator(".files-node-ico").evaluateAll(icons=>new Set(icons.map(icon=>getComputedStyle(icon).color)).size===1));
 const fileRow=page.locator(".files-browser-row").last();const idleBackground=await fileRow.evaluate(row=>getComputedStyle(row).backgroundColor);await fileRow.hover();
 check(width+" file hover preserves unfilled row",await fileRow.evaluate(row=>getComputedStyle(row).backgroundColor)===idleBackground);await capture("files-hover");
 await page.locator(".files-browser-row.is-dir").click();await page.locator(".files-node-name").filter({hasText:"comparison.md"}).waitFor();check(width+" folder opens scoped contents",await page.locator(".files-browser-row").count()===1);await capture("files-folder");
 await page.locator(".files-node-name").filter({hasText:"comparison.md"}).click();
 await page.locator(".file-preview-mode button").last().click();
 await page.locator(".dialog-body .code-block--document pre").waitFor();
 check(width+" file source uses an unframed document pre with controls in the header",await page.locator(".code-block--document").evaluate(node=>getComputedStyle(node).borderTopWidth==="0px" && !node.querySelector(".code-block-toolbar")) && await page.locator(".dialog-head .code-block-document-tools button").count()===2);
 await page.locator(".dialog-head .code-block-document-tools button[aria-haspopup=menu]").press("Enter");
 await page.getByRole("menuitem").waitFor();
 await page.waitForFunction(()=>document.activeElement?.matches('[role="menuitem"]'));
 await page.keyboard.press("Escape");
 await page.getByRole("menuitem").waitFor({state:"detached"});
 check(width+" Escape closes the file copy menu before the preview",await page.locator(".dialog-body .code-block--document").isVisible() && await page.getByRole("menuitem").count()===0);

 await go("?fixture=creation-unavailable&center=work&connection=local&context=supplier&page=records");await center();
 const activityEnd=page.locator('.records-more[data-exhausted="false"]');
 await activityEnd.getByRole("status").waitFor();
 const activityReadCount=(await reads()).length;
 await activityEnd.getByRole("button").click();
 await page.waitForFunction(count=>window.fixtureActivityReads.length>count,activityReadCount);
 check(width+" unavailable creation evidence exposes retry at the feed boundary",await activityEnd.getByRole("status").count()===1);
 await go("?center=settings&section=models");await page.locator(".settings-model-list-item").first().waitFor();
 // On a phone a section is its own view; its back control returns to the section list.
 const openSection=async(name)=>{const tab=page.getByRole("tab",{name,exact:true});if(!await tab.isVisible())await page.locator(".settings-back").click();await tab.click();};
 check(width+" Settings has no category dropdown",await page.locator(".settings-category-picker").count()===0);
 await openSection("执行");await openSection("模型");
 await page.locator(".settings-model-list-item").first().waitFor();
 check(width+" Settings category navigation retains its addressed surface",new URL(page.url()).searchParams.get("section")==="models");
 check(width+" Settings owns one category title",await page.locator(".settings-page-heading h1").count()===1);
 check(width+" Settings retains one page scroll owner",await page.locator(".settings-panel").evaluate(node=>getComputedStyle(node).overflowY==="visible"));

 check(width+" model registry displays registered models",await page.locator(".settings-model-list-item").count()===3);
 check(width+" model metadata readable within cards",await page.locator(".settings-model-list-copy > small").evaluateAll(items=>items.every(item=>item.scrollWidth<=item.clientWidth)));await capture("models");
 for(let tab=0;tab<40 && !await page.evaluate(()=>document.activeElement?.matches(".settings-model-list-item"));tab++)await page.keyboard.press("Tab");
 for(const state of ["selected","unselected"]) {
   check(width+" "+state+" model keyboard focus is visible",await page.evaluate(()=>{
     const card=document.activeElement;if(!card?.matches(".settings-model-list-item:focus-visible"))return false;
     const style=getComputedStyle(card);return style.outlineStyle!=="none" && parseFloat(style.outlineWidth)>0 && style.outlineColor!=="transparent" && style.outlineColor!==style.backgroundColor;
   }));
   await capture("model-keyboard-"+state);
   if(state==="selected")await page.keyboard.press("Tab");
 }

 // Only instance settings expose the sandbox and approval controls.
 for(const mode of ["permissions-off", ""]) {
   await go(`?fixture=${mode}&center=work&connection=local&context=supplier&page=settings&section=execution`);await center();await page.locator(".setting-row").first().waitFor();
   check(width+" context has no sandbox override "+mode,await page.getByRole("radiogroup",{name:"权限",exact:true}).count()===0 && await page.locator(".context-permissions").count()===0);
   check(width+" context does not read a removed rule editor "+mode,await page.evaluate(()=>window.fixturePermissionRequests.length===0));
 }
 await go("?center=settings&section=permissions");await center();
 const presets=page.getByRole("radiogroup",{name:"权限",exact:true});await presets.waitFor();
 for(const label of ["只读","无人值守","完全访问","工作区可写"]) {
   const choice=presets.getByRole("radio",{name:label,exact:true});await choice.click();
   await page.waitForFunction(label=>Array.from(document.querySelectorAll('[role="radio"][aria-checked="true"]')).some(node=>node.textContent===label),label);
   check(width+" instance preset saves "+label,await choice.getAttribute("aria-checked")==="true");
 }
 const network=page.getByRole("switch",{name:"网络",exact:true});check(width+" network starts allowed",await network.isChecked());
 await network.click();await page.waitForFunction(()=>!document.querySelector('[role="switch"][aria-label="网络"]').checked);
 check(width+" network can be disabled",!await network.isChecked());
 await network.click();await page.waitForFunction(()=>document.querySelector('[role="switch"][aria-label="网络"]').checked);
 const allow=page.locator(".permission-allow-list li").filter({hasText:"api.fixture.invalid:443"});await allow.waitFor();
 await allow.getByRole("button",{name:"撤销",exact:true}).click();await allow.waitFor({state:"detached"});
 check(width+" instance Always allow can be revoked",await page.locator(".permission-allow-list li").count()===0);await capture("permissions-instance");
 const selectCategory=openSection;
 await selectCategory("执行");await page.locator(".setting-row").first().waitFor();await selectCategory("权限");await presets.waitFor();
 check(width+" instance settings survive navigation",await presets.getByRole("radio",{name:"工作区可写",exact:true}).getAttribute("aria-checked")==="true" && await network.isChecked() && await page.locator(".permission-allow-list li").count()===0);
 await go("?center=work&connection=local&context=supplier&page=settings&section=execution");await center();await page.locator(".setting-row").first().waitFor();
 const settingsScroll=page.locator(".product-page").filter({has:page.locator(".settings-layout")});
 const settingsOverflow=await settingsScroll.evaluate(node=>node.scrollHeight-node.clientHeight);
 const settingsBox=await page.locator(".settings-panel").boundingBox();await page.mouse.move(Math.min(settingsBox.x+settingsBox.width-4,width-8),Math.min(settingsBox.y+30,700));await page.mouse.wheel(0,1200);
 if(settingsOverflow>1)await page.waitForFunction(()=>document.querySelector(".settings-layout")?.closest(".product-page").scrollTop>0);
 check(width+" Settings fields remain reachable by the main page wheel",settingsOverflow<=1 || await settingsScroll.evaluate(node=>node.scrollTop>0));
 await settingsScroll.evaluate(node=>node.scrollTo(0,0));await capture("settings");
 await go("?center=work&connection=local&context=supplier&page=progress");await center();
 const headMenu=page.locator(".personal-work-head").getByRole("button",{name:"工作操作",exact:true});await headMenu.waitFor();
 check(width+" no element offers the browser's own tooltip but an embedded frame",await page.evaluate(()=>[...document.querySelectorAll("[title]")].every(element=>element.tagName==="IFRAME")));
 check(width+" workspace title and its one actions menu remain directly visible",await page.locator(".personal-work-head h1").count()===1 && await headMenu.isVisible() && !await headMenu.evaluate(node=>node.hasAttribute("title")));
 await go("?center=work&connection=local&context=website&page=progress");await center();
 const runningNote=page.locator(".personal-work-head .page-head-status");await runningNote.waitFor();
 check(width+" a running workspace shows its elapsed time in whole seconds",/^PT\d+S$/.test(await runningNote.locator("time").getAttribute("datetime")));
 await page.evaluate(()=>{const reason=document.querySelector(".personal-work-head .page-head-reason");reason.textContent="等待 ".repeat(60);reason.style.maxWidth="12rem";reason.style.whiteSpace="nowrap";});
 await page.mouse.move(1,1);await page.locator(".personal-work-head .page-head-reason").hover();await page.locator(".tooltip-layer").waitFor();
 check(width+" a clipped status reason reads in full in the product tooltip",(await page.locator(".tooltip-layer").innerText()).startsWith("等待 等待"));
 await page.mouse.move(0,0);
 await go("?center=work&connection=local&context=supplier&page=progress");await center();
 if(width===390)await page.locator(".personal-product-navigation-toggle").click();
 const workspaceRow=page.locator(".personal-sidebar .sidebar-row").filter({hasText:"供应商价格比较"});
 await workspaceRow.click({button:"right"});
 const remainingMenu=page.getByRole("menu",{name:"工作操作",exact:true});await remainingMenu.waitFor();
 const menuItems=remainingMenu.getByRole("menuitem");
 check(width+" workspace menu focuses its first action",await menuItems.first().evaluate(node=>node===document.activeElement));
 await page.keyboard.press("End");check(width+" menu End reaches its final action",await menuItems.last().evaluate(node=>node===document.activeElement));
 await page.keyboard.press("ArrowDown");check(width+" menu arrows wrap between actions",await menuItems.first().evaluate(node=>node===document.activeElement));
 await page.keyboard.press("ArrowUp");await page.keyboard.press("Home");check(width+" menu Home restores its first action",await menuItems.first().evaluate(node=>node===document.activeElement));
 await page.keyboard.press("Escape");await remainingMenu.waitFor({state:"hidden"});
 check(width+" workspace menu Escape restores its opener",await workspaceRow.evaluate(node=>node===document.activeElement));
 await workspaceRow.focus();await page.keyboard.press("Shift+F10");await remainingMenu.waitFor();
 await page.keyboard.press("Tab");await remainingMenu.waitFor({state:"hidden"});
 check(width+" menu Tab dismisses without restoring the opener",!await workspaceRow.evaluate(node=>node===document.activeElement));
 await workspaceRow.focus();await page.keyboard.press("Shift+F10");await remainingMenu.waitFor();
 const outsideControl=width===390?page.locator(".personal-product-navigation-close"):page.locator(".personal-work-navigation").getByRole("button",{name:"概览",exact:true});
 await outsideControl.click();await remainingMenu.waitFor({state:"hidden"});
 const outsideFocusTarget=width===390?page.locator(".personal-product-navigation-toggle"):outsideControl;
 check(width+" outside dismissal leaves focus on its visible control",await outsideFocusTarget.evaluate(node=>node===document.activeElement));
 if(width===390)await outsideFocusTarget.click();
 await workspaceRow.focus();await page.keyboard.press("Shift+F10");await remainingMenu.waitFor();
 await remainingMenu.getByRole("menuitem",{name:"归档",exact:true}).click();
 await remainingMenu.waitFor({state:"hidden"});await page.getByRole("dialog").waitFor();
 check(width+" menu action retains confirmation after its menu closes",await page.getByRole("dialog").isVisible());
 await page.getByRole("dialog").getByRole("button",{name:"取消",exact:true}).click();
 if(width===390 && await page.locator(".personal-product-shell.is-navigation-open").count())await page.locator(".personal-product-navigation-close").click();
 const headActions=page.getByRole("menu",{name:"工作操作",exact:true});
 await headMenu.click();await headActions.getByRole("menuitem",{name:"归档",exact:true}).click();
 await page.getByRole("button",{name:"归档工作区",exact:true}).click();
 await headMenu.click();await headActions.getByRole("menuitem",{name:"恢复",exact:true}).waitFor();await capture("archived");
 await headActions.getByRole("menuitem",{name:"恢复",exact:true}).click();
 await headMenu.click();await headActions.getByRole("menuitem",{name:"归档",exact:true}).waitFor();await page.keyboard.press("Escape");await headActions.waitFor({state:"hidden"});
 await go("?center=work&connection=local&context=supplier&page=progress");await showAgent();check(width+" conversation no JSON or intent names",!/[{}]|choose_one|collect_secret/.test(await page.locator(".agent-panel .personal-agent-conversation").innerText()));await capture("conversation");
 await closeAgent();await go();await page.locator(homeBlockRows()).first().waitFor();if(width===390)await page.locator(".personal-product-navigation-toggle").click();
 if(width===390)await page.locator(".personal-product-navigation-close").click();
 await showAgent();
 await closeAgent();
 await go("?center=work&connection=local&context=supplier&page=applications");await page.locator(".personal-application-document").waitFor();
 check(width+" Applications selected",await page.locator(".personal-work-navigation").getByRole("button",{name:"应用",exact:true}).getAttribute("aria-current")==="page");
 await page.getByRole("button",{name:"新建应用",exact:true}).click();await page.getByRole("dialog").waitFor();await capture("new-application");
 await page.getByRole("dialog").locator("textarea").fill("Synthetic application acceptance request");await page.getByRole("button",{name:"发送请求",exact:true}).click();await page.locator(".agent-panel").waitFor({state:"visible"});
 check(width+" new application sends to exact workspace Agent",await chatTitle()==="供应商价格比较" && new URL(page.url()).searchParams.get("context")==="supplier");
 await page.locator(".agent-panel .chat-bubble-row--user").filter({hasText:"Synthetic application acceptance request"}).waitFor();await closeAgent();
 await go("?center=apps");const appRows=page.locator(".personal-global-apps .personal-submission-row");await appRows.first().waitFor();
 check(width+" Apps center lists the workspace app with its workspace",await appRows.count()===1 && await appRows.locator("strong").innerText()==="每周阅读看板" && await appRows.locator(".personal-submission-source").innerText()==="每周研究整理");await capture("apps-center");
 await appRows.getByRole("button").click();await page.locator(".app-page iframe").waitFor();
 check(width+" Apps center opens the app as its own page",new URL(page.url()).searchParams.get("center")==="app" && new URL(page.url()).searchParams.get("context")==="research");
 await page.frameLocator(".app-page iframe").getByRole("heading",{name:"每周阅读看板",exact:true}).waitFor();
 check(width+" the app page names the app and its workspace",await page.locator(".app-page h1").innerText()==="每周阅读看板" && await page.locator(".app-page-workspace").innerText()==="每周研究整理");
 await showAgent();check(width+" the app page chat talks to its workspace Agent",await chatTitle()==="每周研究整理");await capture("workspace-app");await closeAgent();
 const reportsOverview="?center=work&connection=local&context=reports&page=progress";
 await go();await home.getByRole("searchbox").fill("月度报告");const failedWorkspace=page.locator(homeRows).filter({hasText:"月度报告"});
 await failedWorkspace.locator('[data-tone="danger"]').first().waitFor();
 check(width+" Home represents failed work with one workspace row",await failedWorkspace.count()===1);
 await failedWorkspace.locator(".receipt-directory-row").click();await center();
 const failedRow=page.locator(".workspace-overview-failure");
 await failedRow.waitFor();
 check(width+" failed workspace Overview has one actionable exception",await failedRow.count()===1 && await failedRow.getByRole("button",{name:"再试一次",exact:true}).isVisible());
 await failedRow.scrollIntoViewIfNeeded();await capture("failed-row");
 await failedRow.getByRole("button",{name:"再试一次",exact:true}).click();
 await failedRow.waitFor({state:"hidden"});
 await page.locator('.personal-work-head .page-head-status[data-tone="active"]').waitFor();
 check(width+" Try again admits a new execution of the failed workspace",await page.locator('.personal-work-head .page-head-status[data-tone="active"]').isVisible());
 await showAgent();
 await page.locator(".agent-panel .chat-bubble-row").first().waitFor();
 check(width+" Try again retries without posting a message",await page.locator(".agent-panel .chat-bubble-row--user").count()===1);await closeAgent();
 await go(reportsOverview+"&fixture=failed-code-run-ready");await center();await failedRow.waitFor();
 await failedRow.getByRole("button",{name:"查看详情",exact:true}).click();await page.locator(".code-run-detail").first().waitFor();
 const failurePreview=JSON.parse(new URL(page.url()).searchParams.get("preview"));
 check(width+" See details previews the failed CodeRun of that workspace's Inference",failurePreview.target.contextId==="reports" && failurePreview.target.inferenceId==="reports-run" && failurePreview.focus.codeRunId==="reports-code-run-1");
 await page.keyboard.press("Escape");await page.getByRole("dialog").waitFor({state:"hidden"});
 // A fresh install has no drafts kept from the populated scenarios above.
 // A workspace the person archived refuses messages; one Perdura reclaimed after its Run returned reopens on a message.
 await go("?center=work&connection=local&context=archive&page=progress");await showAgent();
 check(width+" the person's archived workspace keeps its composer disabled",await page.locator(".agent-panel .task-chat-textarea").isDisabled());await closeAgent();
 await go("?center=work&connection=local&context=reclaimed&page=progress");await center();
 await headMenu.click();await headActions.getByRole("menuitem",{name:"恢复",exact:true}).waitFor();await page.keyboard.press("Escape");await headActions.waitFor({state:"hidden"});
 await showAgent();
 const reclaimedComposer=page.locator(".agent-panel .task-chat-textarea");
 check(width+" a reclaimed workspace's composer accepts a message",await reclaimedComposer.isEnabled());
 await reclaimedComposer.fill("请再核对一张八月发票。");await page.locator(".agent-panel .task-chat-send").click();
 await page.locator(".agent-panel .chat-bubble-row--user").filter({hasText:"请再核对一张八月发票。"}).waitFor();await closeAgent();
 await headMenu.click();await headActions.getByRole("menuitem",{name:"归档",exact:true}).waitFor();
 check(width+" a message reopens the reclaimed workspace",await headActions.getByRole("menuitem",{name:"恢复",exact:true}).count()===0);await page.keyboard.press("Escape");await headActions.waitFor({state:"hidden"});
 // Receipt availability and pending decisions are read separately on Home.
 await go("?fixture=receipts-unavailable");await homeDecision.waitFor();
 check(width+" Home retains its decision when the receipt endpoint is unavailable",await homeDecision.count()===1 && await page.locator(homeBlockRows()).count()>1);

 await go("?fixture=activity-volume&center=receipts&from=2026-10-22&through=2026-10-28");
 await periodFigures.getByRole("link").first().click();
 await page.locator(".personal-global-activity .records-reading").waitFor();
 const repliesFocus=JSON.parse(new URL(page.url()).searchParams.get("item"));
 check(width+" Receipts message link carries the selected range to Activity",repliesFocus.filter==="replies" && repliesFocus.dates.from==="2026-10-22" && repliesFocus.dates.through==="2026-10-28");
 const repliesRead=(await reads()).find(read=>read.contextId===null);
 await page.locator(".personal-activity-nav button").last().click();
 const volumeRows=page.locator(".personal-global-activity .records-entry");
 await volumeRows.nth(49).waitFor();
 const initialVolumeReads=(await reads()).filter(read=>read.contextId===null);
 const initialVolumeRead=initialVolumeReads.at(-1);
 check(width+" high-volume Activity starts with a single bounded page",initialVolumeReads.length===2 && initialVolumeRead.cursor===null && initialVolumeRead.limit===50 && await volumeRows.count()===50);
 check(width+" full Activity preserves the exact receipt range",initialVolumeRead.since===repliesRead.since && initialVolumeRead.until===repliesRead.until && initialVolumeRead.until-initialVolumeRead.since===7*86400);
 await page.locator('.records-more[data-exhausted="false"]').scrollIntoViewIfNeeded();
 await volumeRows.nth(50).waitFor();
 const continuationRead=(await reads()).find(read=>read.cursor!==null);
 check(width+" high-volume Activity continues using a cursor and the same date bounds",continuationRead.limit===50 && continuationRead.since===initialVolumeRead.since && continuationRead.until===initialVolumeRead.until && await page.locator(".personal-daily-change-group").count()===0);await capture("activity-volume");

 await go(supplierOverview+"&fixture=long-text");await center();
 const longWork=workRows.filter({hasText:/逐项核对全部供应商/}).locator(".receipt-directory-row");
 await longWork.waitFor();await capture("long-text");
 const completeGoal=await workTitle(longWork).innerText();
 check(width+" long Overview goal stays on one ellipsized line",await workTitle(longWork).evaluate(node=>node.scrollWidth>node.clientWidth && getComputedStyle(node).textOverflow==="ellipsis"));
 await longWork.click();await page.locator(".receipt-paper").getByText(completeGoal,{exact:true}).waitFor();
 check(width+" long Overview row opens the complete owned goal",await page.locator(".receipt-paper").getByText(completeGoal,{exact:true}).isVisible());await page.keyboard.press("Escape");
 await go("?fixture=loading&center=work&connection=local&context=supplier&page=progress");await center();
 await page.locator('.personal-work-loading[aria-busy="true"]').getByRole("heading",{name:"概览",exact:true}).waitFor();
 check(width+" pending progress identifies destination and loading",await page.locator(".personal-work-loading p").filter({hasText:"正在加载概览…"}).isVisible());
 check(width+" pending progress preserves all work destinations",workDestinations>0 && await page.locator(".personal-work-navigation button").count()===workDestinations);await capture("loading");
 await page.evaluate(()=>window.releaseFixtureProgress());
 await workRows.first().waitFor();
 const checkResultSource=async(source)=>{
   await source.filter({hasText:"供应商价格比较：华成"}).waitFor();
   const sourceText=await source.innerText();
   check(width+" result uses the workspace name",sourceText.startsWith("供应商价格比较：华成") && !sourceText.includes("比较三家供应商的含税到货成本"));
   check(width+" result source fits one line with ellipsis",await source.evaluate(element=>{
     const style=getComputedStyle(element);
     const line=document.createRange();
     line.selectNodeContents(element);
     const baselines=new Set([...line.getClientRects()].map(rect=>rect.top));
     return baselines.size===1 && element.scrollWidth>element.clientWidth && style.textOverflow==="ellipsis";
   }));
 };
 await go(globalActivity+"&fixture=long-text");await center();
 const globalResult=page.locator(resultRecord).filter({hasText:supplierResult});
 await globalResult.click();
 await checkResultSource(page.locator(".result-dialog-meta .personal-submission-source"));await capture("result-source-dialog");
 await go(supplierOverview+"&fixture=receipt");await center();
 await workRows.locator("button.receipt-directory-row").click();await capture("receipt-directory");
 await page.locator(".receipt-paper:not(.receipt-paper--status)").waitFor();await capture("item-receipt");
 await page.keyboard.press("Escape");await page.locator(".receipt-sheet").waitFor({state:"hidden"});

 await go("?fixture=receipt-history&center=receipts&from=2026-10-22&through=2026-10-28");
 if(width===390)await center();else await showAgent();
 const forecast=receipts.getByText("Spring forecast",{exact:true});
 await receipts.getByText("Old project handover",{exact:true}).waitFor();
 const groups=receipts.locator(".receipt-workspace-group");
 check(width+" retained receipts are grouped under their workspace names",await groups.filter({hasText:"供应商价格比较"}).getByText("Spring forecast",{exact:true}).count()===1 && await groups.filter({hasText:"九月采购复盘"}).getByText("Old project handover",{exact:true}).count()===1);
 const toolbar=receipts.locator(".results-filter-toolbar");
 // A page wide enough keeps the search and both selects on one row; a narrower
 // one, a phone or a page beside the chat, gives the search its own row and lets
 // the selects share the next. Either way every control is whole: the
 // placeholder and each select's value fit unclipped.
 check(width+" Receipts controls are whole and within the viewport, the search on one row with the selects or above them"+(width===390?" (above them on a phone)":""),await toolbar.evaluate((toolbar,phone)=>{
   const bounds=toolbar.getBoundingClientRect();
   const boxes=[...toolbar.querySelectorAll(".search-field,.select-trigger")].map(control=>control.getBoundingClientRect());
   const [search,workspace,order]=boxes;
   const sameRow=(a,b)=>Math.abs(a.top-b.top)<=1 && a.right<=b.left+1;
   const below=(a,b)=>b.top>=a.bottom-1;
   const input=toolbar.querySelector(".search-field input");
   const inputStyle=getComputedStyle(input);
   const pen=document.createElement("canvas").getContext("2d");pen.font=inputStyle.font;
   const placeholderRoom=input.clientWidth-parseFloat(inputStyle.paddingLeft)-parseFloat(inputStyle.paddingRight);
   const placeholderWhole=input.placeholder!=="" && pen.measureText(input.placeholder).width<=placeholderRoom+1;
   const valuesWhole=[...toolbar.querySelectorAll(".select-trigger__value")].every(value=>value.textContent.trim()!=="" && value.scrollWidth<=value.clientWidth);
   const oneRow=sameRow(search,workspace) && sameRow(workspace,order);
   const stacked=below(search,workspace) && sameRow(workspace,order) && Math.abs(search.left-bounds.left)<=1 && Math.abs(search.right-bounds.right)<=1;
   const arranged=phone ? stacked : oneRow || stacked;
   return boxes.length===3 && arranged && placeholderWhole && valuesWhole
     && boxes.every(box=>Math.abs(box.height-search.height)<=1 && box.left>=bounds.left-1 && box.right<=bounds.right+1 && box.right<=window.innerWidth);
 },width===390));
 const workspaceFilter=receipts.getByRole("button",{name:"按工作筛选"});
 await workspaceFilter.click();await page.getByRole("option",{name:"供应商价格比较",exact:true}).click();
 check(width+" the workspace filter keeps only that workspace's receipts",await groups.count()===1 && await forecast.isVisible() && await receipts.getByText("Old project handover").count()===0);
 await workspaceFilter.click();await page.getByRole("option",{name:"全部工作区",exact:true}).click();
 await receipts.getByText("Old project handover",{exact:true}).waitFor();
 const order=receipts.getByRole("button",{name:"列表顺序"});
 await order.click();await page.getByRole("option",{name:"按最近更新",exact:true}).click();
 check(width+" recency order flattens workspace groups and orders newer work before older work",await groups.count()===0 && (await receipts.locator(".receipt-directory-title strong").allTextContents()).indexOf("Spring forecast") < (await receipts.locator(".receipt-directory-title strong").allTextContents()).indexOf("Old project handover"));
 await receipts.locator(".results-archived").click();await receipts.getByText("Old project handover").waitFor({state:"hidden"});
 check(width+" archived toggle hides archived receipts",await receipts.locator(".results-archived input").isChecked()===false && await forecast.isVisible());await capture("receipts-page");
 await receipts.getByRole("searchbox").fill("forecast");
 check(width+" receipt search narrows the list",await receipts.locator(".receipt-directory-row").count()===1 && await forecast.isVisible());
 check(width+" the search clear action retains toolbar height",await toolbar.evaluate(toolbar=>toolbar.querySelector(".search-field").offsetHeight===toolbar.querySelector(".select-trigger").offsetHeight));
 const receiptsOrigin=page.url();
 await forecast.click();await page.locator(".receipt-paper .receipt-title").waitFor();
 const receiptUrl=new URL(page.url());
 check(width+" dated Receipts opens the exact work receipt without leaving the global list",receiptUrl.searchParams.get("center")==="receipts" && receiptUrl.searchParams.get("from")==="2026-10-22" && JSON.parse(receiptUrl.searchParams.get("preview")).focus.workItemId==="history-work-1");
 await page.keyboard.press("Escape");await page.locator(".receipt-sheet").waitFor({state:"hidden"});
 check(width+" closing the receipt restores its dates, search and opener",page.url()===receiptsOrigin && await receipts.getByRole("searchbox").inputValue()==="forecast" && await forecast.evaluate(node=>node.closest("button")===document.activeElement));

 await go("?center=work&connection=local&context=supplier&page=conversation&fixture=result-versions");
 const originalAttachment=page.locator('[data-chat-message-id="sent-original"] .chat-attachment-file-open');
 await originalAttachment.click();
 const originalFile=page.getByRole("dialog").filter({hasText:"supplier-comparison.md"});
 await originalFile.getByText("三家供应商的原始报价。").waitFor();
 check(width+" the message attachment opens the exact original file",await originalFile.isVisible());
 await page.keyboard.press("Escape");
 const draftAttachment=page.locator('[data-chat-message-id="sent-draft"]');
 await draftAttachment.locator(".chat-attachment-image").waitFor();
 check(width+" the file-only message has one inline SVG attachment",await draftAttachment.locator(".chat-attachment-image").count()===1 && await draftAttachment.locator(".chat-bubble").count()===0);
 await draftAttachment.locator(".chat-attachment-tile-open").click();
 const draftFile=page.getByRole("dialog").filter({hasText:"draft-outline.svg"});
 await draftFile.locator(".files-document-image").waitFor();
 await capture("message-svg");
 await draftFile.getByRole("button",{name:"原文",exact:true}).click();
 await draftFile.getByText(/steelblue/).waitFor();
 check(width+" the SVG attachment preview switches to its source",await draftFile.locator(".files-document-image").count()===0);
 await page.keyboard.press("Escape");

 await go(supplierOverview+"&fixture=result-versions");await center();
 await page.locator(overviewRows).getByRole("button",{name:/^supplier-comparison.md/}).waitFor();
 check(width+" Overview only shows files from Work completion",await page.locator(overviewRows).getByRole("button",{name:/draft-outline/}).count()===0);
 await go(supplierActivity+"&fixture=result-versions");await center();
 await page.locator(resultRecord).filter({hasText:supplierResult}).first().click();
 await page.locator(".result-dialog-actions .select-trigger").click();
 const versions=page.getByRole("option");
 check(width+" result revisions remain selectable in the Activity preview",await versions.count()===2 && (await versions.first().innerText()).includes("2") && (await versions.last().innerText()).includes("1"));
 await versions.last().click();
 const originalVersion=JSON.parse(new URL(page.url()).searchParams.get("preview"));
 check(width+" choosing an earlier version opens its immutable result",originalVersion.focus.submissionId==="submission-original");
 await page.keyboard.press("Escape");
 if(width!==390) {
   await go(supplierActivity);
   await showAgent();
   await page.locator(".agent-panel .task-chat-textarea").fill("Retain the draft through the side preview");
   const row=page.locator(resultRecord).filter({hasText:supplierResult});
   const dialog=page.locator(".result-dialog");
   await row.click();
   const picker=dialog.locator(".dialog-view-switch button");
   await picker.press("Enter");
   const options=page.locator('[role="listbox"] .select-option__label');
   await options.last().waitFor();
   check(width+" preview layout options are fully readable",await options.evaluateAll(labels=>labels.length===3 && labels.every(label=>label.scrollWidth<=label.clientWidth)));
   await picker.press("Home");
   await picker.press("Enter");
   await page.locator(".result-dialog.modal-surface--side").waitFor();
   const close = dialog.locator(".dialog-head-controls > button").first();
   check(width+" side preview occupies the right slot and hides the conversation",!await page.locator(".agent-panel").isVisible() && await dialog.evaluate(node=>{const box=node.getBoundingClientRect();return box.left>=document.querySelector(".personal-product-main").getBoundingClientRect().right && box.right<innerWidth && box.top>0;}));
   check(width+" preview close names the same action in its tooltip and for assistive technology",await close.evaluate(button=>Boolean(button.getAttribute("aria-label")) && button.getAttribute("aria-label")===button.dataset.tooltip));
   if(width===1440) {
     await dialog.locator(".result-dialog-meta").waitFor();
     await capture("side-preview-close");
   }
   let resizedWidth;
   if (width === 1440) {
     const separator = page.locator(".workspace-aside").getByRole("separator");
     const handle = await separator.boundingBox();
     const initialWidth = (await dialog.boundingBox()).width;
     await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2);
     await page.mouse.down();
     await page.mouse.move(handle.x - 44, handle.y + handle.height / 2);
     await page.mouse.up();
     resizedWidth = (await dialog.boundingBox()).width;
     check("Side preview responds to dragging the dock separator", resizedWidth > initialWidth);
   }
   await close.click();
   await dialog.waitFor({state:"hidden"});
   await page.locator(".agent-panel .task-chat-textarea").waitFor();
   check(width+" closing a side preview restores the conversation draft",await page.locator(".agent-panel .task-chat-textarea").inputValue()==="Retain the draft through the side preview");
   if (resizedWidth !== undefined) {
     const chat = page.locator(".agent-panel");
     check("Chat keeps the width set while reading a preview", Math.abs((await chat.boundingBox()).width - resizedWidth) < 1);
     await page.reload();
     await chat.waitFor();
     check("Reload restores the resized dock", Math.abs((await chat.boundingBox()).width - resizedWidth) < 1);
   }
   await row.click();
   check(width+" preview remembers the side view",await dialog.evaluate(node=>node.classList.contains("modal-surface--side")));
   await picker.press("Enter");
   await picker.press("Home");
   await picker.press("ArrowDown");
   await picker.press("Enter");
   await page.keyboard.press("Escape");
   await closeAgent();
 }
 await go(activityLocation({from:"2026-10-28",through:"2026-10-28"})+"&fixture=resource-navigation");
 const dateFilter=page.locator(".personal-global-activity .briefing-date-trigger");
 const resultDialog=page.locator(".result-dialog");
 const sourceRow=page.locator(resultRecord).filter({hasText:"Recorded Personal report 6"});await sourceRow.waitFor();await capture("results-full-list");
 await sourceRow.scrollIntoViewIfNeeded();
 const originUrl=page.url(),originTop=await sourceRow.evaluate(node=>node.getBoundingClientRect().top);
 await sourceRow.click();await resultDialog.waitFor();
 check(width+" a Personal result previews over ownerless global Activity",new URL(page.url()).searchParams.get("center")==="history" && !new URL(page.url()).searchParams.has("context") && await page.locator(".personal-global-activity").isVisible());
 const resultPreview=JSON.parse(new URL(page.url()).searchParams.get("preview"));
 check(width+" result preview states exact immutable owner",resultPreview.target.contextId==="personal" && resultPreview.focus.submissionId==="recorded-report-5");
 await resultDialog.getByRole("button",{name:"supplier-comparison.html",exact:true}).click();await page.locator("[role=dialog] iframe").waitFor();
 const reportUrl=page.url();
 const report=page.frameLocator("[role=dialog] iframe");await report.getByRole("heading",{name:"Report overview",exact:true}).waitFor();
 await report.getByRole("link",{name:"Report section",exact:true}).click();
 check(width+" artifact fragment scrolls inside its document",await report.locator("body").evaluate(()=>location.hash==="#details" && scrollY>0));
 await report.getByRole("link",{name:"Internal page",exact:true}).click();await report.getByRole("heading",{name:"Internal report page",exact:true}).waitFor();
 await report.getByRole("link",{name:"Absolute report section",exact:true}).click();
 check(width+" fully qualified artifact fragment remains local",await report.locator("body").evaluate(()=>location.hash==="#details" && scrollY>0));
 await report.getByRole("button",{name:"Change report hash",exact:true}).click();
 check(width+" artifact's own script retains hash navigation",await report.locator("body").evaluate(()=>location.hash==="#script-route"));
 check(width+" artifact JS router retains its handler",await page.locator("[role=dialog] > .dialog-body > [role=status]").count()===0);
 await report.getByRole("link",{name:"Missing linked page",exact:true}).click();await page.getByRole("status").filter({hasText:"此文件预览不包含"}).waitFor();
 check(width+" unsupported linked file keeps report and global body",await report.getByRole("heading",{name:"Internal report page",exact:true}).isVisible() && page.url()===reportUrl);
 const pageCount=page.context().pages().length;sandboxProbe=true;
 const topRefusal=page.waitForEvent("console",{predicate:message=>sandboxRefusal(message) && message.text().includes("allow-top-navigation")});await report.getByRole("link",{name:"Top navigation",exact:true}).click();await topRefusal;
 const popupRefusal=page.waitForEvent("console",{predicate:message=>sandboxRefusal(message) && message.text().includes("allow-popups")});await report.getByRole("link",{name:"External page",exact:true}).click();await popupRefusal;sandboxProbe=false;
 check(width+" artifact cannot navigate top or create an ungranted popup",page.url()===reportUrl && page.context().pages().length===pageCount);
 await report.getByRole("button",{name:"Handle first Escape in report",exact:true}).click();await page.keyboard.press("Escape");await report.getByText("Handled inside report",{exact:true}).waitFor();
 check(width+" artifact-owned Escape remains local",await page.locator("[role=dialog]").count()===2);await capture("result-html-preview");
 await page.keyboard.press("Escape");await page.locator("[role=dialog] iframe").waitFor({state:"hidden"});
 check(width+" iframe Escape dismisses only its nearest modal",await page.locator("[role=dialog]").count()===1);
 check(width+" nested dismissal immediately restores its initiating control",await resultDialog.getByRole("button",{name:"supplier-comparison.html",exact:true}).evaluate(node=>document.activeElement===node));
 await page.keyboard.press("Escape");await resultDialog.waitFor({state:"hidden"});await page.waitForURL(originUrl);
 check(width+" result Escape restores exact origin URL and filter",page.url()===originUrl && (await dateFilter.innerText()).trim()==="2026-10-28");
 check(width+" result dismissal restores reader scroll and focus on Activity",Math.abs(await sourceRow.evaluate(node=>node.getBoundingClientRect().top)-originTop)<=1 && await sourceRow.evaluate(node=>document.activeElement===node));
 await page.goForward();await resultDialog.waitFor();await page.goBack();await resultDialog.waitFor({state:"hidden"});
 check(width+" result Back and Forward preserve global origin",page.url()===originUrl);
 await page.locator(resultRecord).filter({hasText:supplierResult}).click();await resultDialog.waitFor();
 await overview.locator(".receipt-directory-row").filter({hasText:planGoal}).waitFor();
 check(width+" workspace result opens over its owning Overview",new URL(page.url()).searchParams.get("center")==="work" && new URL(page.url()).searchParams.get("context")==="supplier" && await overview.isVisible());
 await resultDialog.getByRole("button",{name:"打开工作区",exact:true}).click();
 check(width+" explicit workspace action leaves the exact workspace Overview open",new URL(page.url()).searchParams.get("center")==="work" && new URL(page.url()).searchParams.get("context")==="supplier" && !new URL(page.url()).searchParams.has("preview"));
 await page.close();
 }
 await verifyPreviewLayoutSwitches();
 if(errors.length) console.error(JSON.stringify(errors,null,2));check("No JavaScript or fixture errors",errors.length===0);check("No network requests",external.length===0);
 await fs.writeFile(path.join(output,"verification.json"),JSON.stringify({checks,errors,external,sandboxRefusals},null,2));console.log(JSON.stringify({checks:checks.length,errors,external,expectedSandboxRefusals:sandboxRefusals.length}));
} catch(error) {console.error("Last passed fixture check:",checks.at(-1) ?? "none");if(errors.length)console.error(JSON.stringify(errors,null,2));throw error;
} finally {deadline.removeEventListener("abort",closeOnDeadline);await browser.close();}
