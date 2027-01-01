import { chromium } from "playwright";
import { FLOW_OBSERVATION_BACKSTOP_MS, underObservationBackstop } from "./observationBackstop.mjs";
import assert from "node:assert/strict";
import { authenticateDashboard } from "./dashboardAuthentication.mjs";

const [baseUrl, contextId, inferenceId, applicationId] = process.argv.slice(2);
if ([baseUrl, contextId, inferenceId, applicationId].some((value) => value === undefined)) {
  throw new Error("pluginAuthoringFrameFlow: expected exact application ownership");
}

const browser = await chromium.launch({ headless: true });
try {
  const page = underObservationBackstop(await browser.newPage({ viewport: { width: 1440, height: 900 } }));
  const url = new URL("/dashboard/ui", baseUrl);
  url.searchParams.set("center", "work");
  url.searchParams.set("connection", "local");
  url.searchParams.set("context", contextId);
  url.searchParams.set("inference", inferenceId);
  url.searchParams.set("page", "applications");
  url.searchParams.set("item", JSON.stringify({ kind: "application", applicationId }));
  const frame = page.frameLocator("iframe.dashboard-frame");
  const commandModule = /\/bridge\/v1\/contexts\/[^/]+\/[^/]+\/plugins\/[^/]+\/dashboard\/app\.js$/;
  let releaseCommandModule;
  const commandModuleGate = new Promise((resolve) => { releaseCommandModule = resolve; });
  await page.route(commandModule, async (route) => {
    await commandModuleGate;
    await route.continue();
  }, { times: 1 });
  const moduleRequested = page.waitForRequest(commandModule);
  try {
    await page.goto(url.toString(), { waitUntil: "domcontentloaded" });
    await authenticateDashboard(page);
    await moduleRequested;
    const button = frame.getByRole("button", { name: "calculator.calculate", exact: true });
    assert.equal(await button.isEnabled(), false);
  } finally {
    releaseCommandModule();
  }
  async function submit(target, port, request, expected) {
    await target.getByLabel("Request (JSON)").fill(JSON.stringify(request));
    await target.getByRole("button", { name: port, exact: true }).click();
    const result = target.getByRole("status");
    await result.filter({ hasText: JSON.stringify(expected, null, 2) }).waitFor();
    return JSON.parse(await result.textContent());
  }
  const first = { expression: "1 + 2 * 3", result: "7" };
  const { result: verifiedResult, history: verifiedHistory } = await submit(
    frame, "calculator.calculate", { expression: first.expression },
    { result: first.result, history: [first] },
  );
  const { history: clearedHistory } = await submit(
    frame, "calculator.history", { action: "clear" }, { history: [] },
  );
  const previewUrl = new URL("/dashboard/ui", baseUrl);
  previewUrl.searchParams.set("center", "receipts");
  previewUrl.searchParams.set("preview", JSON.stringify({ target: { connectionId: "local", contextId, inferenceId }, focus: { kind: "application", applicationId } }));
  const receiptsBundle = /\/assets\/GlobalReceiptsRoute-[^/]+\.js$/;
  let releaseReceipts;
  const receiptsGate = new Promise((resolve) => { releaseReceipts = resolve; });
  await page.route(receiptsBundle, async (route) => {
    await receiptsGate;
    await route.continue();
  }, { times: 1 });
  const receiptsRequested = page.waitForRequest(receiptsBundle);
  await page.goto(previewUrl.toString(), { waitUntil: "domcontentloaded" });
  const previewFrame = page.frameLocator("[role=dialog] iframe.dashboard-frame");
  await previewFrame.getByLabel("Request (JSON)").fill("Preview stays with its owner");
  await receiptsRequested;
  // The preview portal can be ready while its independently lazy center is not.
  const backgroundReceipts = page.locator(".personal-global-results");
  assert.equal(await backgroundReceipts.count(), 0);
  releaseReceipts();
  await backgroundReceipts.waitFor();
  await previewFrame.locator("body").evaluate(() => { history.pushState({ view: "detail" }, "", "#detail"); location.hash = "#local-router"; });
  await previewFrame.locator("body").evaluate(() => { if (location.hash !== "#local-router") throw new Error("The application router did not advance"); });
  assert.equal(await backgroundReceipts.count(), 1);
  assert.equal(new URL(page.url()).searchParams.get("center"), "receipts");
  await page.keyboard.press("Escape");
  await page.locator("[role=dialog]").waitFor({ state: "hidden" });
  assert.equal(new URL(page.url()).searchParams.get("center"), "receipts");
  assert.equal(new URL(page.url()).searchParams.has("preview"), false);

  const reopenedHistory = [];
  async function verifyOwnedApplication(applicationFrame, expression, expectedResult) {
    await applicationFrame.getByLabel("Request (JSON)").waitFor();
    const owner = await applicationFrame.locator("body").evaluate((_body, backstop) => new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        window.removeEventListener("message", receive);
        reject(new Error("Application owner handshake timed out"));
      }, backstop);
      function receive(event) {
        if (event.source !== window.parent || event.origin !== location.origin || event.data?.type !== "perdura.context.value") return;
        clearTimeout(timeout);
        window.removeEventListener("message", receive);
        resolve(event.data.context);
      }
      window.addEventListener("message", receive);
      window.parent.postMessage({ type: "perdura.context.get" }, location.origin);
    }), FLOW_OBSERVATION_BACKSTOP_MS);
    assert.equal(owner.context_id, contextId);
    assert.equal(owner.inference_id, inferenceId);
    assert.equal(owner.ui_id, applicationId);
    const retainedHistory = await applicationFrame.locator("body").evaluate(() => window.perdura.plugin.call("calculator.history", { action: "get" }));
    assert.deepEqual(retainedHistory.history, reopenedHistory);
    reopenedHistory.push({ expression, result: expectedResult });
    await submit(applicationFrame, "calculator.calculate", { expression }, {
      result: expectedResult, history: reopenedHistory,
    });
  }

  await page.goto(previewUrl.toString(), { waitUntil: "domcontentloaded" });
  await verifyOwnedApplication(previewFrame, "6 * 7", "42");
  await page.keyboard.press("Escape");
  await page.locator("[role=dialog]").waitFor({ state: "hidden" });
  assert.equal(new URL(page.url()).searchParams.get("center"), "receipts");
  await page.goto(previewUrl.toString(), { waitUntil: "domcontentloaded" });
  await verifyOwnedApplication(previewFrame, "8 * 8", "64");
  await page.keyboard.press("Escape");
  await page.locator("[role=dialog]").waitFor({ state: "hidden" });

  await page.goto(url.toString(), { waitUntil: "domcontentloaded" });
  await verifyOwnedApplication(frame, "9 * 9", "81");
  // Wait for the new document, rather than accidentally using the old iframe.
  const iframe = page.frames().find((candidate) => candidate.parentFrame() === page.mainFrame());
  assert.ok(iframe);
  await Promise.all([
    page.waitForEvent("framenavigated", { predicate: (navigated) => navigated === iframe }),
    page.locator("iframe.dashboard-frame").evaluate((element) => { element.src = element.src; }),
  ]);
  await verifyOwnedApplication(frame, "10 * 10", "100");
  await page.reload({ waitUntil: "domcontentloaded" });
  await verifyOwnedApplication(frame, "11 * 11", "121");
  await page.goto(new URL("/dashboard/ui?center=receipts", baseUrl).toString(), { waitUntil: "domcontentloaded" });
  await page.locator(".personal-global-results").waitFor();
  assert.equal(await page.locator("iframe.dashboard-frame").count(), 0);
  await page.goBack({ waitUntil: "domcontentloaded" });
  await verifyOwnedApplication(frame, "12 * 12", "144");
  assert.equal(new URL(page.url()).searchParams.get("context"), contextId);
  assert.equal(new URL(page.url()).searchParams.get("inference"), inferenceId);
  const refusal = await frame.locator("body").evaluate(async () => {
    try {
      await window.perdura.plugin.call("calculator.calculate", { expression: "1 / 0" });
      return { rejected: false, message: "" };
    } catch (error) {
      return { rejected: true, code: error.code };
    }
  });
  assert.equal(refusal.rejected, true);
  assert.equal(refusal.code, "command_failed");
  const historyAfterRefusal = await frame.locator("body").evaluate(() => window.perdura.plugin.call("calculator.history", { action: "get" }));
  assert.deepEqual(historyAfterRefusal.history, reopenedHistory);
  process.stdout.write(JSON.stringify({
    verified_result: verifiedResult,
    verified_history: JSON.stringify(verifiedHistory),
    cleared_history: JSON.stringify(clearedHistory),
  }) + "\n");
} finally {
  await browser.close();
}
