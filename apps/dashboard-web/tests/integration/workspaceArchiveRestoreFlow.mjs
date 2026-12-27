import { authenticateDashboard } from "./dashboardAuthentication.mjs";
import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";

const [baseUrl, contextId] = process.argv.slice(2);
if ([baseUrl, contextId].some((value) => value === undefined)) {
  throw new Error("workspaceArchiveRestoreFlow: expected baseUrl and contextId");
}

const browser = await chromium.launch();
try {
  const context = underObservationBackstop(await browser.newContext({ locale: "en-US", viewport: { width: 1440, height: 900 } }));
  const page = await context.newPage();
  const capture = async (state) => {
    const directory = process.env.PERDURA_BROWSER_CAPTURE_DIR;
    if (directory === undefined) return;
    await mkdir(directory, { recursive: true });
    await page.evaluate(() => document.fonts.ready);
    for (const width of [1440, 768, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await page.screenshot({ path: join(directory, `${state}-${width}.png`), animations: "disabled" });
    }
    await page.setViewportSize({ width: 1440, height: 900 });
  };
  const apiRequests = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname.startsWith("/api/v1/") || url.pathname.startsWith("/ui-api/v1/")) {
      apiRequests.push({ method: request.method(), path: url.pathname });
    }
  });
  const waitForMutation = (suffix) => page.waitForResponse((response) => {
    const url = new URL(response.url());
    return response.request().method() === "POST" && url.pathname.endsWith(suffix);
  });
  const readPins = () => page.evaluate(() => {
    const raw = window.localStorage.getItem("perdura.personal.work-pins");
    if (raw === null) return { pins: [], archivedContexts: undefined };
    return JSON.parse(raw);
  });
  const conversation = new URL("/dashboard/ui?center=work&connection=local&page=conversation", baseUrl);
  conversation.searchParams.set("context", contextId);
  const isDirectoryRead = ({ method, path }) => method === "GET" && path === "/ui-api/v1/workspaces";
  // Each start of the event stream announces a full refresh, which reads the
  // list again. The stream waits until the reads of the page itself are counted.
  const { promise: streamMayStart, resolve: startStream } = Promise.withResolvers();
  await page.route("**/ui-api/v1/events/stream*", async (route) => {
    await streamMayStart;
    await route.continue();
  });
  await page.goto(conversation.toString(), { waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);
  await page.getByText("Ready for archive.", { exact: true }).waitFor({ state: "visible" });
  const directoryReads = apiRequests.filter(isDirectoryRead).length;
  if (directoryReads !== 1) throw new Error(`Conversation startup requested the workspace list ${directoryReads} times`);
  const refreshed = page.waitForRequest((request) => isDirectoryRead({ method: request.method(), path: new URL(request.url()).pathname }));
  startStream();
  await refreshed;
  await page.unrouteAll({ behavior: "ignoreErrors" });

  const url = new URL("/dashboard/ui?center=work&connection=local", baseUrl);
  await page.goto(url.toString(), { waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);
  const card = page.locator(`.personal-work-card[data-context-id="${contextId}"]`);
  await card.waitFor({ state: "visible" });
  const openCardMenu = async (action) => {
    await card.getByRole("button", { name: "Work actions", exact: true }).click();
    const button = page.getByRole("menu", { name: "Work actions", exact: true }).getByRole("menuitem", { name: action, exact: true });
    await button.waitFor({ state: "visible" });
    return button;
  };
  await (await openCardMenu("Pin")).click();
  const pinned = (await readPins()).pins;
  if (!pinned.some((owner) => owner.contextId === contextId && owner.connectionId === "local")) {
    throw new Error("workspaceArchiveRestoreFlow: pin did not record the workspace owner");
  }
  await capture("work-before-archive");
  const archiveButton = await openCardMenu("Archive");
  await archiveButton.click();
  const [archivedHttp] = await Promise.all([
    waitForMutation(":archive"),
    page.getByRole("dialog").getByRole("button", { name: "Archive workspace", exact: true }).click(),
  ]);
  if (!archivedHttp.ok()) {
    throw new Error(`workspaceArchiveRestoreFlow: archive returned ${archivedHttp.status()} ${await archivedHttp.text()}`);
  }
  await card.waitFor({ state: "hidden" });
  const afterArchive = await readPins();
  if (afterArchive.archivedContexts !== undefined || JSON.stringify(afterArchive.pins) !== JSON.stringify(pinned)) {
    throw new Error("workspaceArchiveRestoreFlow: archive changed pins or wrote a presentation archive list");
  }
  await page.reload({ waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);
  const filters = page.locator(".personal-directory-filters");
  const archivedTab = filters.getByRole("button", { name: /^Archived(?: · \d+)?$/ });
  await archivedTab.waitFor({ state: "visible" });
  if (await card.count() !== 0) throw new Error("workspaceArchiveRestoreFlow: archived work was visible on the Work filter");
  await capture("work-archived-hidden");
  await archivedTab.click();
  await card.waitFor({ state: "visible" });
  await capture("work-archived-view");
  const restoreButton = await openCardMenu("Restore");
  const [restoredHttp] = await Promise.all([
    waitForMutation(":restore"),
    restoreButton.click(),
  ]);
  if (!restoredHttp.ok()) {
    throw new Error(`workspaceArchiveRestoreFlow: restore returned ${restoredHttp.status()} ${await restoredHttp.text()}`);
  }
  await card.waitFor({ state: "hidden" });
  await capture("work-archive-empty");
  const afterRestore = await readPins();
  if (afterRestore.archivedContexts !== undefined || JSON.stringify(afterRestore.pins) !== JSON.stringify(pinned)) {
    throw new Error("workspaceArchiveRestoreFlow: restore changed pins or wrote a presentation archive list");
  }
  await filters.getByRole("button", { name: "Work", exact: true }).click();
  await card.waitFor({ state: "visible" });
  await page.reload({ waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);
  await card.waitFor({ state: "visible" });
  await openCardMenu("Unpin");
  const mutatingApiRequests = apiRequests.filter(({ method }) => !["GET", "HEAD", "OPTIONS"].includes(method));
  if (!mutatingApiRequests.some(({ path }) => path.endsWith(":archive"))) {
    throw new Error(`workspaceArchiveRestoreFlow: archive did not POST :archive ${JSON.stringify(mutatingApiRequests)}`);
  }
  if (!mutatingApiRequests.some(({ path }) => path.endsWith(":restore"))) {
    throw new Error(`workspaceArchiveRestoreFlow: restore did not POST :restore ${JSON.stringify(mutatingApiRequests)}`);
  }
  process.stdout.write(`${JSON.stringify({ context_id: contextId, archived_then_restored: true, api_requests: apiRequests, mutating_api_requests: mutatingApiRequests })}\n`);
} finally {
  await browser.close();
}
