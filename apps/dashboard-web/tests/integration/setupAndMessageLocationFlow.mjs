import { authenticateDashboard } from "./dashboardAuthentication.mjs";
import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";
import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";

const [mode, baseUrl, ...argumentsForMode] = process.argv.slice(2);

if (mode === undefined || baseUrl === undefined) {
  throw new Error(
    "setupAndMessageLocationFlow: expected mode and baseUrl",
  );
}

const browser = await chromium.launch();
let page;
let captured = false;
async function captureJourney() {
  const directory = process.env.PERDURA_BROWSER_CAPTURE_DIR;
  if (directory === undefined || page === undefined) return;
  await mkdir(directory, { recursive: true });
  await writeFile(join(directory, `${mode}-geometry.json`), JSON.stringify(await page.evaluate(() => ({
    url: location.href,
    viewport: [...document.querySelectorAll(".agent-thread-viewport")].map((element) => ({ height: element.clientHeight, scrollTop: element.scrollTop, scrollHeight: element.scrollHeight, top: element.getBoundingClientRect().top })),
    rows: [...document.querySelectorAll("[data-chat-message-id]")].map((element) => ({ id: element.dataset.chatMessageId, className: element.className, top: element.getBoundingClientRect().top, height: element.getBoundingClientRect().height, flow: element.closest("[data-flow-item-key]")?.outerHTML.slice(0, 400) })),
  }))), "utf-8");
  for (const width of [1280, 1440, 768]) {
    await page.setViewportSize({ width, height: 900 });
    await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await page.screenshot({ path: join(directory, `${mode}-${width}.png`), fullPage: true, animations: "disabled" });
  }
  captured = true;
}
try {
  const context = underObservationBackstop(await browser.newContext({
    viewport: { width: 1280, height: 900 },
    locale: "en-US",
  }));
  page = await context.newPage();
  const requestedPaths = [];
  page.on("response", (response) => {
    const url = new URL(response.url());
    if (
      url.pathname.startsWith("/api/v1/") ||
      url.pathname.startsWith("/ui-api/v1/")
    ) {
      requestedPaths.push(`${response.status()} ${url.pathname}${url.search}`);
    }
  });

  if (mode === "setup") {
    const url = new URL("/dashboard/ui", baseUrl);
    url.searchParams.set("center", "setup");
    await page.goto(url.toString(), { waitUntil: "domcontentloaded" });
    await authenticateDashboard(page);
    await page.locator(".setup-first-run").waitFor({
      state: "visible",
    });
    const wordmark = page.locator(".setup-wordmark").getByRole("img");
    await wordmark.waitFor({ state: "visible" });
    const observation = await page.evaluate((paths) => {
      return {
        dismiss_control_count: document.querySelectorAll(
          ".overlay-stack .setup-overlay-close",
        ).length,
        requested_paths: paths,
        url: window.location.href,
      };
    }, requestedPaths);
    await captureJourney();
    process.stdout.write(`${JSON.stringify({ ...observation, wordmark_visible: await wordmark.isVisible() })}\n`);
  } else if (mode === "message") {
    const [contextId, channelId, workItemId, workItemGoal, messageId] = argumentsForMode;
    if (
      contextId === undefined ||
      channelId === undefined ||
      workItemId === undefined ||
      workItemGoal === undefined ||
      messageId === undefined
    ) {
      throw new Error(
        "setupAndMessageLocationFlow message: expected contextId, channelId, workItemId, WorkItem goal, and MessageId",
      );
    }
    const url = new URL("/dashboard/ui", baseUrl);
    url.searchParams.set("center", "work");
    url.searchParams.set("connection", "local");
    url.searchParams.set("context", contextId);
    await page.goto(url.toString(), { waitUntil: "domcontentloaded" });
    await authenticateDashboard(page);
    // Completed plans stay available through their recorded changes in Activity.
    await page.locator(".workspace-overview footer").getByRole("link").click();
    const workItemNode = page.locator('[data-kind="work_change"]').filter({ has: page.getByText(workItemGoal, { exact: true }) }).last();
    await workItemNode.waitFor({ state: "visible" });
    const conversationShowingBeforeClick = await page.locator(".agent-panel").count() > 0;
    const chatToggleVisibleBeforeClick = await page.locator(".agent-panel-toggle").isVisible();
    // The one toggle closes the column and reopens it.
    await page.locator(".agent-panel-toggle").click();
    await page.locator(".agent-panel").waitFor({ state: "detached" });
    const chatClosedByToggle = await page.locator(".agent-panel").count() === 0;
    await page.locator(".agent-panel-toggle").click();
    await page.locator(".agent-panel").waitFor({ state: "visible" });

    const bodyUrl = page.url();
    await workItemNode.click();
    await page.waitForFunction(({ contextId, workItemId }) => {
      const preview = JSON.parse(new URL(window.location.href).searchParams.get("preview") ?? "null");
      return preview?.target.connectionId === "local" && preview.target.contextId === contextId && preview.target.inferenceId === null && preview.focus.kind === "work_item" && preview.focus.workItemId === workItemId;
    }, { contextId, workItemId });
    const previewUrl = new URL(page.url());
    previewUrl.searchParams.delete("preview");
    if (previewUrl.href !== bodyUrl) throw new Error("Plan review replaced its mounted workspace owner");
    const dialog = page.getByRole("dialog");
    await dialog.waitFor();
    if (await dialog.locator("pre, details").count() !== 0) throw new Error("Plan review must stay a summary");
    await dialog.locator(".records-code-run").first().click();
    await page.locator(".code-run-detail .code-block").first().waitFor();
    // The removed raw plan inspector no longer owns Message evidence. An
    // incoming Message URL shows the workspace and opens its conversation in
    // the chat column at the exact Channel/Message.
    const messageUrl = new URL(page.url());
    messageUrl.searchParams.delete("preview");
    messageUrl.searchParams.delete("run");
    messageUrl.searchParams.set("page", "conversation");
    messageUrl.searchParams.set("item", JSON.stringify({ kind: "message", channelId, messageId }));
    await page.goto(messageUrl.href, { waitUntil: "domcontentloaded" });
    await authenticateDashboard(page);
    await page.waitForFunction(({ contextId, messageId }) => {
      const url = new URL(window.location.href);
      const conversation = document.querySelector(".agent-panel .personal-conversation");
      return url.searchParams.get("center") === "work" && url.searchParams.get("context") === contextId && url.searchParams.get("page") === null && conversation?.querySelector(`[data-chat-message-id="${CSS.escape(messageId)}"]`) != null;
    }, { contextId, messageId });
    await page.waitForFunction(
      (expectedMessageId) =>
        document.querySelector(".agent-thread-viewport") !== null &&
        document.querySelector(
          `.agent-thread-viewport [data-chat-message-id="${CSS.escape(expectedMessageId)}"]`,
        ) !== null,
      messageId,
    );

    // The located Message is marked; a wait that never sees the mark fails
    // here rather than reporting an observation taken before it.
    await page
      .locator(
        `[data-chat-message-id="${messageId}"].is-jump-target`,
      )
      .waitFor({ state: "attached" });
    const highlighted = true;
    const observation = await page.evaluate(
      ({ expectedMessageId, paths, wasConversationShowingBeforeClick }) => {
        const target = document.querySelector(
          `[data-chat-message-id="${CSS.escape(expectedMessageId)}"]`,
        );
        const errors = [...document.querySelectorAll(".error-note")]
          .map((element) => element.textContent?.trim() ?? "")
          .filter((text) => text !== "");
        // Every message box can carry an outward ring (jump flash, pending
        // flash, focus). The thread viewport clips, and box-shadow never joins
        // scrollable overflow, so a box flush against the clip edge loses that
        // side of its ring outright. Measure the room each side actually has.
        const viewport = document.querySelector(".agent-thread-viewport");
        const targetBox = target?.getBoundingClientRect();
        const viewportBox = viewport?.getBoundingClientRect();
        const clipBox =
          viewport === null
            ? null
            : (() => {
                const rect = viewport.getBoundingClientRect();
                const left = rect.left + viewport.clientLeft;
                return { left, right: left + viewport.clientWidth };
              })();
        const boxes =
          clipBox === null
            ? []
            : [
                ...document.querySelectorAll(
                  ".agent-thread-viewport .chat-bubble, .agent-thread-viewport .chat-system-notice",
                ),
              ].map((element) => {
                const rect = element.getBoundingClientRect();
                return {
                  left: rect.left - clipBox.left,
                  right: clipBox.right - rect.right,
                };
              });
        const ringSpread = (element) => {
          if (element === null) {
            return null;
          }
          const shadow = getComputedStyle(element).boxShadow;
          const lengths = [...shadow.matchAll(/(-?[\d.]+)px/g)].map((match) =>
            Number.parseFloat(match[1]),
          );
          return lengths.length < 4 ? null : lengths[3];
        };
        const round = (value) => Math.round(value * 100) / 100;
        return {
          conversation_showing_before_click: wasConversationShowingBeforeClick,
          error_texts: errors,
          full_message_id_visible: target?.dataset.chatMessageId ?? null,
          target_visible: targetBox !== undefined && viewportBox !== undefined && targetBox.top >= viewportBox.top && targetBox.bottom <= viewportBox.bottom,
          jump_target_ring_spread_px: ringSpread(
            target?.querySelector(".chat-bubble, .chat-system-notice") ?? null,
          ),
          message_box_count: boxes.length,
          message_min_left_room_px:
            boxes.length === 0
              ? null
              : round(Math.min(...boxes.map((box) => box.left))),
          message_min_right_room_px:
            boxes.length === 0
              ? null
              : round(Math.min(...boxes.map((box) => box.right))),
          requested_paths: paths,
          reserved_ring_gutter_px: Number.parseFloat(
            getComputedStyle(document.documentElement).getPropertyValue(
              "--ring-spread-max",
            ),
          ),
          target_class: target?.className ?? "",
          url: window.location.href,
        };
      },
      {
        expectedMessageId: messageId,
        paths: requestedPaths,
        wasConversationShowingBeforeClick: conversationShowingBeforeClick,
      },
    );
    await captureJourney();
    process.stdout.write(
      `${JSON.stringify({ ...observation, highlighted, chat_toggle_visible_before_click: chatToggleVisibleBeforeClick, chat_closed_by_toggle: chatClosedByToggle })}\n`,
    );
  } else if (mode === "home") {
    // No Context in the URL must remain Home even when actual Contexts exist.
    const attentionResponse = page.waitForResponse((response) => new URL(response.url()).pathname === "/ui-api/v1/attention" && response.ok());
    await page.goto(new URL("/dashboard/ui", baseUrl).toString(), { waitUntil: "domcontentloaded" });
    await authenticateDashboard(page);
    await page.locator(".personal-home").waitFor({ state: "visible" });
    await attentionResponse;
    await page.locator(".home-workspaces [data-home-block]:not([data-home-block=next]) .subject-row-copy strong").first().waitFor({ state: "visible" });
    const observation = await page.evaluate((paths) => {
      const surface = document.querySelector(".personal-home");
      const rect = surface?.getBoundingClientRect();
      const entry = document.querySelector(".agent-panel-toggle");
      const entryRect = entry?.getBoundingClientRect();
      return {
        error_texts: [...document.querySelectorAll(".error-note")].map((row) => row.textContent.trim()).filter(Boolean),
        home_present: surface !== null,
        home_visible: rect !== undefined && rect.width > 0 && rect.height > 0,
        home_workspace_titles: [...document.querySelectorAll(".home-workspaces [data-home-block]:not([data-home-block=next]) .subject-row-copy strong")]
          .map((title) => title.textContent.trim()),
        personal_entry_visible: entryRect !== undefined && entryRect.width > 0 && entryRect.height > 0 && getComputedStyle(entry).visibility !== "hidden",
        requested_paths: paths,
        url: window.location.href,
      };
    }, requestedPaths);
    await captureJourney();
    process.stdout.write(`${JSON.stringify(observation)}\n`);
  } else if (mode === "sign-in-link" || mode === "connect") {
    // A fresh browser opens the link `perdura start` prints; the page's own
    // console and every refused response are what this observes.
    const [signInUrl, apiBase, apiKey, modelName] = argumentsForMode;
    if (signInUrl === undefined) throw new Error("setupAndMessageLocationFlow: expected the sign-in link");
    const consoleErrors = [];
    const refusedResponses = [];
    page.on("console", (message) => {
      if (message.type() === "error") consoleErrors.push(message.text());
    });
    page.on("response", (response) => {
      if (response.status() >= 400) refusedResponses.push(`${response.status()} ${response.request().method()} ${new URL(response.url()).pathname}`);
    });
    await page.goto(signInUrl, { waitUntil: "domcontentloaded" });
    const form = page.locator(".setup-first-run form.model-connect-form");
    await form.waitFor({ state: "visible" });
    if (mode === "connect") {
      if (apiBase === undefined || apiKey === undefined || modelName === undefined) {
        throw new Error("setupAndMessageLocationFlow: connect expects an API base, a key and a model name");
      }
      await form.locator('[aria-haspopup="listbox"]').click();
      await page.locator('[role="option"][data-value="openai"]').click();
      await form.locator("input").nth(0).fill(modelName);
      await form.locator('input[type="password"]').fill(apiKey);
      await form.locator("input").nth(2).fill(apiBase);
      await form.locator('button[type="submit"]').click();
      // Completed setup lands on Home, which opens on the first conversation.
      await page.locator(".setup-first-run").waitFor({ state: "detached" });
      await page.locator(".personal-first-use-guide").waitFor({ state: "visible" });
    }
    process.stdout.write(`${JSON.stringify({
      console_errors: consoleErrors,
      refused_responses: refusedResponses,
      requested_paths: requestedPaths,
      url: page.url(),
    })}\n`);
  } else {
    throw new Error(
      `setupAndMessageLocationFlow: unsupported mode=${JSON.stringify(mode)}`,
    );
  }
} finally {
  if (!captured) await captureJourney();
  await browser.close();
}
