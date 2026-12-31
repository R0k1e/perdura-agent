import { authenticateDashboard } from "./dashboardAuthentication.mjs";
import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";
import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";

const [baseUrl, contextId, channelId, messageId, requestTitle, requestBody, locale = "en-US", action = "pending"] = process.argv.slice(2);
if ([baseUrl, contextId, channelId, messageId, requestTitle, requestBody].some((value) => value === undefined)) {
  throw new Error("pendingRequestFromSettingsFlow: expected baseUrl, contextId, channelId, messageId, request title, and request body");
}

const captureDirectory = process.env.PERDURA_BROWSER_CAPTURE_DIR === undefined ? undefined : join(process.env.PERDURA_BROWSER_CAPTURE_DIR, locale, action);
const browser = await chromium.launch();
let page;
let captured = false;
async function captureJourney() {
  const directory = captureDirectory;
  if (directory === undefined || page === undefined) return;
  await mkdir(directory, { recursive: true });
  await writeFile(join(directory, "pending-request-geometry.json"), JSON.stringify(await page.evaluate(() => ({
    url: location.href,
    viewport: [...document.querySelectorAll(".agent-thread-viewport")].map((element) => ({ height: element.clientHeight, scrollTop: element.scrollTop, scrollHeight: element.scrollHeight, top: element.getBoundingClientRect().top })),
    rows: [...document.querySelectorAll("[data-chat-message-id]")].map((element) => ({ id: element.dataset.chatMessageId, className: element.className, top: element.getBoundingClientRect().top, height: element.getBoundingClientRect().height, flow: element.closest("[data-flow-item-key]")?.outerHTML.slice(0, 400) })),
  }))), "utf-8");
  for (const width of [1440, 768]) {
    await page.setViewportSize({ width, height: 900 });
    await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await page.screenshot({ path: join(directory, `pending-request-${width}.png`), fullPage: true, animations: "disabled" });
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  captured = true;
}

async function checkApprovalInConversation() {
  const chat = underObservationBackstop(await browser.newPage({ locale, viewport: { width: 1440, height: 900 } }));
  try {
    const url = new URL("/dashboard/ui?center=work&connection=local&page=conversation", baseUrl);
    url.searchParams.set("context", contextId);
    await chat.goto(url.href, { waitUntil: "domcontentloaded" });
    await authenticateDashboard(chat);
    const viewport = chat.locator(".agent-thread-viewport:visible");
    const card = viewport.locator(`[data-chat-message-id="${messageId}"]`);
    const approve = card.locator('[data-decision="approve"]');
    await approve.waitFor({ state: "visible" });
    await chat.evaluate(() => document.fonts.ready);
    for (const width of [1440, 390]) {
      await chat.setViewportSize({ width, height: width === 390 ? 844 : 900 });
      const box = await viewport.boundingBox();
      if (box === null) throw new Error("The conversation is not visible");
      await chat.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      const distance = await approve.evaluate(button => {
        const area = button.closest(".agent-thread-viewport").getBoundingClientRect();
        return button.getBoundingClientRect().bottom - area.bottom + area.height / 5;
      });
      await chat.mouse.wheel(0, distance);
      const latest = chat.locator(".agent-scroll-bottom-button:not(.agent-jump-unread-button)");
      await latest.waitFor({ state: "visible" });
      await chat.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      const overlap = await viewport.evaluate(node => {
        const visible = node.getBoundingClientRect();
        return [...node.parentElement.querySelectorAll(".agent-scroll-bottom-button")].some(control => {
          const button = control.getBoundingClientRect();
          return button.top < visible.bottom && button.bottom > visible.top;
        });
      });
      if (overlap) throw new Error(`The scroll controls overlap the conversation at ${width}px`);
      const visible = await approve.evaluate(button => {
        const area = button.closest(".agent-thread-viewport").getBoundingClientRect();
        const target = button.getBoundingClientRect();
        return target.top >= area.top && target.bottom <= area.bottom;
      });
      if (!visible) throw new Error(`The approval button is clipped at ${width}px`);
      await approve.click({ trial: true });
      if (captureDirectory !== undefined) {
        await chat.screenshot({ path: join(captureDirectory, `conversation-${width}.png`), animations: "disabled" });
      }
      await latest.click();
      await chat.waitForFunction(() => {
        const node = document.querySelector(".agent-thread-viewport");
        return Math.abs(node.scrollHeight - node.clientHeight - node.scrollTop) <= 1;
      });
    }
  } finally {
    await chat.close();
  }
}

try {
  const requestedPaths = [];
  page = underObservationBackstop(await browser.newPage({ viewport: { width: 1440, height: 900 }, locale }));
  const chinese = locale === "zh-CN";
  const responseRequests = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && new URL(request.url()).pathname.endsWith("/channels/messages/respond")) responseRequests.push(request);
  });
  page.on("response", (response) => { if (response.ok()) requestedPaths.push(new URL(response.url()).pathname); });
  const settingsUrl = new URL("/dashboard/ui?center=settings", baseUrl);
  await page.goto(settingsUrl.toString(), { waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);
  await page.locator(".personal-sidebar").getByRole("button", { name: chinese ? "首页" : "Home", exact: true }).waitFor({ state: "visible" });
  await page.locator(".personal-workspace-overview").click();
  const directoryFilters = page.locator(".personal-directory-filters");
  await directoryFilters.waitFor({ state: "visible" });
  const archiveFilter = directoryFilters.getByRole("button", { name: chinese ? /^已归档/ : /^Archived/ });
  await archiveFilter.click();
  if (await archiveFilter.getAttribute("aria-current") !== "page") throw new Error("Workspace directory did not select its archived filter");
  const archiveDirectoryGeometry = await directoryFilters.evaluate(directory => ({
    width: directory.getBoundingClientRect().width,
    controls: [...directory.querySelectorAll("button")].map(control => ({
      label: control.textContent.trim(),
      scrollWidth: control.scrollWidth,
      clientWidth: control.clientWidth,
    })),
  }));
  if (archiveDirectoryGeometry.width <= 0 || archiveDirectoryGeometry.controls.some(control => control.scrollWidth > control.clientWidth)) throw new Error(`Workspace archive directory controls must remain readable: ${JSON.stringify(archiveDirectoryGeometry)}`);
  // Settings navigation reaches the actual inline Home decision surface.
  await page.locator(".personal-sidebar").getByRole("button", { name: chinese ? "首页" : "Home", exact: true }).click();
  if (action === "approve") {
    const approval = page.locator('[data-home-block="waiting"] .personal-inline-decision').filter({ has: page.locator('[data-decision="approve"]') });
    await approval.waitFor({ state: "visible" });
    await captureJourney();
    await checkApprovalInConversation();
    const submitted = page.waitForResponse(response => response.request().method() === "POST" && new URL(response.url()).pathname.endsWith("/channels/messages/respond"));
    await approval.locator('[data-decision="approve"]').first().click();
    const response = await submitted;
    if (!response.ok() || responseRequests.length !== 1) throw new Error("Home approval did not send one successful response");
    const payload = response.request().postDataJSON();
    if (new URL(response.url()).pathname !== `/ui-api/v1/contexts/${contextId}/channels/messages/respond` || payload.channel_id !== channelId || payload.reply_to_message_id !== messageId || payload.response?.decision !== "approve") {
      throw new Error("Home approval addressed a different request");
    }
    await approval.waitFor({ state: "detached" });
    process.stdout.write(JSON.stringify(payload) + "\n");
  } else {
    const request = page.locator(".personal-home .personal-inline-decision").filter({ hasText: requestTitle });
    await request.waitFor({ state: "visible" });
    if (responseRequests.length !== 0) throw new Error("Navigation submitted a response before a decision");
    const draftComment = "Keep this release draft until I decide.";
    const noteSummary = request.locator("summary").getByText(chinese ? "补充说明" : "Add a note", { exact: true });
    await noteSummary.click();
    await request.locator("textarea").fill(draftComment);
    await noteSummary.click();
    await request.locator("textarea").waitFor({ state: "hidden" });
    await noteSummary.click();
    if (await request.locator("textarea").inputValue() !== draftComment) throw new Error("Reopening the optional comment discarded the pending response comment");
    const refreshed = page.waitForResponse(response => response.ok() && new URL(response.url()).pathname === `/ui-api/v1/contexts/${contextId}/channels/${channelId}/messages`);
    await page.evaluate(() => { window.dispatchEvent(new Event("offline")); });
    await page.evaluate(() => { window.dispatchEvent(new Event("online")); });
    await refreshed;
    if (await request.locator("textarea").inputValue() !== draftComment) throw new Error("Refreshing the request discarded the pending response comment");
    const source = page.locator('[data-home-block="waiting"] .subject-rows > li').filter({ has: page.locator(".personal-inline-decision").filter({ hasText: requestTitle }) });
    await source.locator(".subject-row-copy button").click();
    await page.locator(".workspace-overview").waitFor({ state: "visible" });
    await page.locator(".personal-sidebar").getByRole("button", { name: chinese ? "首页" : "Home", exact: true }).click();
    await request.waitFor({ state: "visible" });
    if (!(await request.locator("textarea").isVisible())) await noteSummary.click();
    if (await request.locator("textarea").inputValue() !== draftComment) throw new Error("Navigating to the source work and Home discarded the pending response comment");
    const bodyUrl = page.url();
    await request.getByRole("button", { name: chinese ? "是" : "Yes", exact: true }).click({ trial: true });
    const noButton = request.getByRole("button", { name: chinese ? "否" : "No", exact: true });
    const noLabel = await noButton.textContent();
    // The column starts open on a wide window; its one toggle closes and reopens it.
    await page.locator(".agent-panel").waitFor({ state: "visible" });
    await page.locator(".agent-panel-toggle").click();
    await page.locator(".agent-panel").waitFor({ state: "detached" });
    await page.locator(".agent-panel-toggle").click();
    await page.locator(".agent-panel").waitFor({ state: "visible" });
    await page.locator(".agent-panel .agent-thread-viewport").waitFor({ state: "visible" });
    if (responseRequests.length !== 0) throw new Error("Navigation submitted a response before a decision");
    const observation = await request.evaluate((card, { contextId, channelId, paths, expectedBodyUrl, requestTitle, requestBody }) => {
      const url = new URL(window.location.href);
      const rect = card.getBoundingClientRect();
      return {
        center: url.searchParams.get("center"),
        context_id_matches: paths.includes(`/ui-api/v1/contexts/${contextId}/channels/${channelId}/messages`),
        channel_id_matches: paths.includes(`/ui-api/v1/contexts/${contextId}/channels/${channelId}/messages`),
        body_url_unchanged: window.location.href === expectedBodyUrl,
        body_home_visible: document.querySelector(".personal-home") !== null,
        rail_visible: document.querySelector(".agent-panel")?.getBoundingClientRect().width > 0,
        errors: [...document.querySelectorAll(".error-note")].map(row => row.textContent.trim()).filter(Boolean),
        decision_card_count: [...document.querySelectorAll(".personal-inline-decision")].filter(row => row.textContent.includes(requestTitle)).length,
        decision_visible: rect.width > 0 && rect.height > 0 && card.textContent.includes(requestTitle) && card.textContent.includes(requestBody),
        settings_to_attention_navigation_succeeded: true,
        conversation_visible: document.querySelector(".agent-thread-viewport") !== null,
        url: window.location.href,
      };
    }, { contextId, channelId, paths: requestedPaths, expectedBodyUrl: bodyUrl, requestTitle, requestBody });
    await captureJourney();
    observation.archive_controls_readable = archiveDirectoryGeometry.width > 0 && archiveDirectoryGeometry.controls.length === 2 && archiveDirectoryGeometry.controls.every(control => control.scrollWidth <= control.clientWidth);
    observation.no_label = noLabel;
    observation.response_url = null;
    observation.response_payload = null;
    observation.response_status = null;
    if (action === "respond") {
      await page.locator(".agent-panel .personal-agent-actions .btn").last().click();
      await page.locator(".agent-panel").waitFor({ state: "detached" });
      const responsePromise = page.waitForResponse((response) => response.request().method() === "POST" && new URL(response.url()).pathname.endsWith("/channels/messages/respond"));
      await noButton.click();
      const response = await responsePromise;
      if (responseRequests.length !== 1) throw new Error(`Expected one decision response, received ${responseRequests.length}`);
      observation.response_url = new URL(response.url()).pathname;
      observation.response_payload = response.request().postDataJSON();
      observation.response_status = response.status();
    }
    if (captureDirectory !== undefined) {
      await writeFile(join(captureDirectory, "pending-request-observation.json"), JSON.stringify(observation), "utf-8");
    }
    process.stdout.write(`${JSON.stringify(observation)}\n`);
  }
} finally {
  if (!captured) await captureJourney();
  await browser.close();
}
