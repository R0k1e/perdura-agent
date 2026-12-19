import { authenticateDashboard } from "./dashboardAuthentication.mjs";
import { chromium } from "playwright";
import { FLOW_OBSERVATION_BACKSTOP_MS, underObservationBackstop } from "./observationBackstop.mjs";

const [baseUrl, choiceContextId, sendContextId, ...extraContextIds] = process.argv.slice(2);
if (baseUrl === undefined || choiceContextId === undefined || sendContextId === undefined) {
  throw new Error("twoTabsDoNotBlockInteractionsFlow: expected baseUrl, choiceContextId, and sendContextId");
}

function conversationUrl(contextId) {
  const url = new URL("/dashboard/ui", baseUrl);
  url.searchParams.set("center", "work");
  url.searchParams.set("connection", "local");
  url.searchParams.set("context", contextId);
  url.searchParams.set("page", "conversation");
  return url.toString();
}

function isEventStream(request) {
  return request.headers().accept === "text/event-stream";
}

function waitForContextStreams(context, contextId) {
  return context.waitForEvent("request", {
    predicate: (request) => isEventStream(request) && request.method() === "POST"
      && request.postDataJSON().subscriptions.some((entry) => entry.url.includes(`/contexts/${contextId}/channels/`))
      && request.postDataJSON().subscriptions.some((entry) => entry.url.includes(`/contexts/${contextId}/inferences/`)),
  });
}

function waitForPost(page, suffix) {
  return page.waitForResponse((response) => {
    const path = new URL(response.url()).pathname;
    return response.request().method() === "POST" && path.endsWith(suffix);
  });
}

const browser = await chromium.launch();
const context = underObservationBackstop(await browser.newContext({ viewport: { width: 1440, height: 900 }, locale: "en-US" }));
const liveStreams = new Set();
context.on("page", (page) => page.on("framenavigated", (frame) => {
  if (frame !== page.mainFrame()) return;
  // A committed navigation ends the preceding document's fetch ownership.
  for (const request of liveStreams) if (request.frame() === frame) liveStreams.delete(request);
}));
context.on("response", (response) => { if (isEventStream(response.request()) && response.status() === 200) liveStreams.add(response.request()); });
context.on("requestfinished", (request) => liveStreams.delete(request));
context.on("requestfailed", (request) => liveStreams.delete(request));
const choicePage = await context.newPage();
const sendPage = await context.newPage();
try {
  const choiceStreams = waitForContextStreams(context, choiceContextId);
  const sendStreams = waitForContextStreams(context, sendContextId);
  await choicePage.goto(conversationUrl(choiceContextId), { waitUntil: "domcontentloaded" });
  await authenticateDashboard(choicePage);
  await sendPage.goto(conversationUrl(sendContextId), { waitUntil: "domcontentloaded" });
  await choicePage.locator(".agent-chat-surface:visible").waitFor({ state: "visible" });
  await sendPage.locator(".agent-chat-surface:visible").waitFor({ state: "visible" });
  await choicePage.locator(".agent-panel .personal-conversation").getByText("Blue", { exact: true }).waitFor({ state: "visible" });
  await sendPage.locator(".agent-panel .task-chat-textarea").waitFor({ state: "visible" });
  await choiceStreams;
  await sendStreams;
  const allContextIds = [choiceContextId, sendContextId, ...extraContextIds];
  if (new Set(allContextIds).size !== 6) throw new Error("Expected six different workspace owners");
  const allStreams = context.waitForEvent("response", {
    predicate: (response) => isEventStream(response.request()) && response.status() === 200
      && allContextIds.every((id) => response.request().postDataJSON().subscriptions.some((entry) => entry.url.includes(`/contexts/${id}/channels/`))),
  });
  const extraPages = [];
  for (const contextId of extraContextIds) {
    const page = await context.newPage();
    extraPages.push(page);
    await page.goto(conversationUrl(contextId), { waitUntil: "domcontentloaded" });
    await page.locator(".agent-panel .task-chat-textarea").waitFor({ state: "visible" });
  }
  const multiplexed = await allStreams;
  const directoryStarted = performance.now();
  const directory = await sendPage.evaluate(async (backstop) => {
    const response = await fetch("/ui-api/v1/workspaces", { signal: AbortSignal.timeout(backstop) });
    return response.status;
  }, FLOW_OBSERVATION_BACKSTOP_MS);
  const directoryMilliseconds = performance.now() - directoryStarted;
  const choicePeerOpen = sendPage.isClosed() === false;
  const sendPeerOpen = choicePage.isClosed() === false;
  await choicePage.locator(".agent-panel .personal-conversation").getByText("Blue", { exact: true }).click();
  const [choice] = await Promise.all([
    waitForPost(choicePage, "/channels/messages/respond"),
    choicePage.locator(".agent-panel .personal-conversation").getByRole("button", { name: "Submit", exact: true }).click(),
  ]);
  const handedOff = context.waitForEvent("response", {
    predicate: (response) => isEventStream(response.request()) && response.status() === 200
      && allContextIds.every((id) => response.request().postDataJSON().subscriptions.some((entry) => entry.url.includes(`/contexts/${id}/channels/`))),
  }).catch(error => error);
  const leaderPage = multiplexed.request().frame().page();
  const leaderContextId = new URL(leaderPage.url()).searchParams.get("context");
  if (!allContextIds.includes(leaderContextId)) throw new Error("The stream leader must belong to one of the six workspace documents");
  await leaderPage.reload({ waitUntil: "domcontentloaded" });
  // The chat column's open state is kept in this browser, so the reload reopens it on the workspace's Agent.
  await leaderPage.locator(".agent-panel .task-chat-textarea").waitFor({ state: "visible" });
  const handoff = await handedOff;
  if (handoff instanceof Error) throw handoff;
  await sendPage.locator(".agent-panel .task-chat-textarea").fill("Continue after the browser stream leader reloads.");
  const sendStarted = performance.now();
  const [sent] = await Promise.all([
    waitForPost(sendPage, "/messages"),
    sendPage.getByRole("button", { name: "Send message", exact: true }).click(),
  ]);
  const sendMilliseconds = performance.now() - sendStarted;
  const openTabs = context.pages().filter((page) => !page.isClosed()).length;
  const liveStreamCount = liveStreams.size;
  const removedContextId = extraContextIds.at(-1);
  const releasedSubscription = context.waitForEvent("response", {
    predicate: (response) => isEventStream(response.request()) && response.status() === 200
      && response.request().postDataJSON().subscriptions.every((entry) => !entry.url.includes(`/contexts/${removedContextId}/`)),
  });
  await extraPages.at(-1).close();
  await releasedSubscription;
  process.stdout.write(`${JSON.stringify({
    directory_status: directory,
    directory_ms: directoryMilliseconds,
    send_ms: sendMilliseconds,
    live_streams: liveStreamCount,
    closed_subscription_released: true,
    leader_handoff: true,
    open_tabs: openTabs,
    choice_status: choice.status(),
    send_status: sent.status(),
    choice_peer_open: choicePeerOpen && sendPage.isClosed() === false,
    send_peer_open: sendPeerOpen && choicePage.isClosed() === false,
  })}\n`);
} finally {
  await browser.close();
}
