import { chromium } from "playwright";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { authenticateDashboard } from "./dashboardAuthentication.mjs";
import { FLOW_OBSERVATION_BACKSTOP_MS } from "./observationBackstop.mjs";

// Opens Receipts after Perdura answered a request itself, reports what is
// listed there, then opens the listed row with the chat closed and reports
// whether the chat came up on the conversation that sent the request.
// The caller asserts on the report.
//   <baseUrl> <locale> <request text>
const [baseUrl, locale = "en-US", request] = process.argv.slice(2);
if (baseUrl === undefined || request === undefined) throw new Error("receiptsListPersonalWorkFlow: expected baseUrl, locale and request text");

const captureDirectory = process.env.PERDURA_BROWSER_CAPTURE_DIR === undefined ? undefined : join(process.env.PERDURA_BROWSER_CAPTURE_DIR, locale);
const browser = await chromium.launch({ headless: true });
try {
  const context = await browser.newContext({ locale, viewport: { width: 1440, height: 900 } });
  // Opens Receipts at one width and waits until its list either lists work or states there is none.
  const openReceipts = async (width, height) => {
    const page = await context.newPage();
    await page.setViewportSize({ width, height });
    await page.goto(new URL("/dashboard/ui?center=receipts", baseUrl).toString(), { waitUntil: "domcontentloaded" });
    await authenticateDashboard(page);
    await page.waitForFunction(() => document.querySelector(".personal-global-results :is(.receipt-directory-entry, .surface-empty-state)") !== null, undefined, { timeout: FLOW_OBSERVATION_BACKSTOP_MS }).catch(() => undefined);
    if (captureDirectory !== undefined) {
      await mkdir(captureDirectory, { recursive: true });
      await page.evaluate(() => document.fonts.ready);
      await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await page.screenshot({ path: join(captureDirectory, `receipts-${width}.png`), animations: "disabled", fullPage: true });
    }
    return page;
  };

  const page = await openReceipts(1440, 900);
  const receipts = page.locator(".personal-global-results");
  const groups = await receipts.locator(".receipt-workspace-group h2").allTextContents();
  const entries = receipts.locator(".receipt-directory-entry");
  const listed = await entries.count();
  const emptyShown = await receipts.locator(".surface-empty-state").count() > 0;
  let opened = null;
  if (listed > 0) {
    const panel = page.locator(".agent-panel");
    if (await panel.count() > 0) {
      await page.locator(".agent-panel-toggle").first().click();
      await panel.waitFor({ state: "detached", timeout: FLOW_OBSERVATION_BACKSTOP_MS });
    }
    await entries.first().locator(".receipt-directory-row").click();
    await panel.waitFor({ state: "visible", timeout: FLOW_OBSERVATION_BACKSTOP_MS });
    const showsRequest = await panel.getByText(request, { exact: true }).first().waitFor({ state: "visible", timeout: FLOW_OBSERVATION_BACKSTOP_MS }).then(() => true, () => false);
    opened = { chat_shown: await panel.isVisible(), shows_request: showsRequest };
  }
  await openReceipts(390, 844);
  process.stdout.write(JSON.stringify({ groups, listed, empty_shown: emptyShown, opened }));
} finally {
  await browser.close();
}
