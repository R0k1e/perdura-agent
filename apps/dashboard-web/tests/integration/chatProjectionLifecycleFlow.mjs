import { authenticateDashboard } from "./dashboardAuthentication.mjs";
import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";

const [baseUrl, contextId, inferenceId] = process.argv.slice(2);

if (
  baseUrl === undefined ||
  contextId === undefined ||
  inferenceId === undefined
) {
  throw new Error(
    "chatProjectionLifecycleFlow: expected baseUrl, contextId, and inferenceId",
  );
}

const browser = await chromium.launch();
try {
  const page = underObservationBackstop(await browser.newPage({ viewport: { width: 1440, height: 900 } }));
  const url = new URL("/dashboard/ui", baseUrl);
  url.searchParams.set("center", "work");
  url.searchParams.set("connection", "local");
  url.searchParams.set("context", contextId);
  url.searchParams.set("page", "conversation");
  await page.goto(url.toString(), { waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);

  // The shell keeps an unselected recipient's window mounted but hidden; the flow reads the shown one.
  const shown = (selector) => page.locator(selector).filter({ visible: true });
  const chat = shown(".agent-chat-surface");
  await chat.waitFor({ state: "visible" });
  const bodyUrl = page.url();
  const timeOrigin = await page.evaluate(() => performance.timeOrigin);

  const channelResponse = await page.evaluate(async ({ requestedContextId }) => {
    const response = await fetch(
      `/ui-api/v1/contexts/${encodeURIComponent(requestedContextId)}/channels`,
      { credentials: "same-origin" },
    );
    return { status: response.status, body: await response.text() };
  }, { requestedContextId: contextId });
  if (channelResponse.status !== 200) {
    throw new Error(
      `chatProjectionLifecycleFlow: channel lookup returned ${channelResponse.status}: ${channelResponse.body}`,
    );
  }
  const channels = JSON.parse(channelResponse.body);
  const defaultChannel = channels.find((channel) => channel.is_default);
  if (defaultChannel === undefined) {
    throw new Error(
      "chatProjectionLifecycleFlow: the Context has no default Channel",
    );
  }

  const messageResponse = await page.evaluate(async ({ requestedContextId, requestedChannelId }) => {
    const response = await fetch(
      `/ui-api/v1/contexts/${encodeURIComponent(requestedContextId)}/channels/${encodeURIComponent(requestedChannelId)}/messages`,
      {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": "dashboard-chat-projection-lifecycle",
          "X-Request-ID": "dashboard-chat-projection-lifecycle-request",
        },
        body: JSON.stringify({
          message: "Refresh the working state without a browser reload.",
          reply_to_message_id: null,
        }),
      },
    );
    return { status: response.status, body: await response.text() };
  }, { requestedContextId: contextId, requestedChannelId: defaultChannel.channel_id });
  if (messageResponse.status !== 200) {
    throw new Error(
      `chatProjectionLifecycleFlow: message delivery returned ${messageResponse.status}: ${messageResponse.body}`,
    );
  }

  const phase = shown(".personal-conversation");
  const working = shown('.personal-conversation[data-run-phase="running"], .personal-conversation[data-run-phase="queued"]');
  await working.waitFor({ state: "visible" });
  const phases = [await phase.getAttribute("data-run-phase")];
  await shown('.personal-conversation[data-run-phase="succeeded"]').waitFor({ state: "visible" });
  phases.push(await phase.getAttribute("data-run-phase"));
  const bodyUrlPreserved = page.url() === bodyUrl;
  const terminalResponse = await page.evaluate(async ({ requestedContextId, requestedChannelId }) => {
    const response = await fetch(`/ui-api/v1/contexts/${encodeURIComponent(requestedContextId)}/channels/${encodeURIComponent(requestedChannelId)}/messages`, {
      method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", "Idempotency-Key": "dashboard-chat-projection-terminal", "X-Request-ID": "dashboard-chat-projection-terminal-request" },
      body: JSON.stringify({ message: "Finish this execution after its recorded wait.", reply_to_message_id: null }),
    });
    return response.status;
  }, { requestedContextId: contextId, requestedChannelId: defaultChannel.channel_id });
  if (terminalResponse !== 200) throw new Error(`terminal message delivery returned ${terminalResponse}`);
  await working.waitFor({ state: "visible" });
  phases.push(await phase.getAttribute("data-run-phase"));
  await shown('.personal-conversation[data-run-phase="succeeded"]').waitFor({ state: "visible" });
  phases.push(await phase.getAttribute("data-run-phase"));
  const input = shown(".task-chat-textarea");
  await input.fill("A retained draft after execution settled");
  const receivingRow = shown(".chat-bubble-row").filter({ hasText: "Refresh the working state without a browser reload." });
  const messageId = JSON.parse(messageResponse.body).message_id;
  const messages = await page.evaluate(async ({ requestedContextId, requestedChannelId }) => {
    const response = await fetch(`/ui-api/v1/contexts/${encodeURIComponent(requestedContextId)}/channels/${encodeURIComponent(requestedChannelId)}/messages`, {
      credentials: "same-origin",
    });
    if (!response.ok) throw new Error(`message evidence lookup returned ${response.status}`);
    return response.json();
  }, { requestedContextId: contextId, requestedChannelId: defaultChannel.channel_id });
  const receiving = messages.messages.find((message) => message.message_id === messageId)?.inference_inbox_deliveries.find((delivery) => delivery.phase === "consumed");
  if (receiving === undefined || receiving.inference_id === inferenceId) throw new Error("The Chat input must have an exact receiving Inference in a fresh execution");
  const receivingInference = receivingRow.getByRole("button", { name: "Open the inference that read it", exact: true });
  await receivingInference.waitFor({ state: "visible" });
  await receivingRow.hover();
  await receivingInference.click();
  await page.waitForFunction(() => {
    const url = new URL(location.href);
    return JSON.parse(url.searchParams.get("preview") ?? "null")?.focus.kind === "inference";
  });
  await page.locator(".work-run").waitFor({ state: "visible" });
  const destination = new URL(page.url());
  const selectedPreview = JSON.parse(destination.searchParams.get("preview") ?? "null");
  const exactInferenceOpen = selectedPreview?.target.connectionId === "local" && selectedPreview.target.contextId === receiving.context_id && selectedPreview.target.inferenceId === receiving.inference_id && selectedPreview.focus.kind === "inference";
  destination.searchParams.delete("preview");
  if (destination.href !== bodyUrl) throw new Error("Opening the receiving Inference replaced the mounted conversation owner");
  process.stdout.write(`${JSON.stringify({ phases, chat_open: await chat.isVisible(), body_url_preserved: bodyUrlPreserved, exact_inference_open: exactInferenceOpen, draft_retained: await input.inputValue() === "A retained draft after execution settled", no_reload: await page.evaluate(() => performance.timeOrigin) === timeOrigin, message_statuses: [messageResponse.status, terminalResponse] })}\n`);
} finally {
  await browser.close();
}
