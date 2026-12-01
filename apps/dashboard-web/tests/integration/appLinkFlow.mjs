import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";
import assert from "node:assert/strict";
import { authenticateDashboard } from "./dashboardAuthentication.mjs";

// Opens the exact link an Agent read for an app and reports the page it lands on.
const [link] = process.argv.slice(2);
if (link === undefined) throw new Error("appLinkFlow: expected the Agent's app link");

const browser = await chromium.launch({ headless: true });
try {
  const page = underObservationBackstop(await browser.newPage({ viewport: { width: 1440, height: 900 } }));
  await page.goto(link, { waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);
  const frame = page.frameLocator(".app-page iframe.dashboard-frame");
  await frame.getByRole("button", { name: "calculator.calculate", exact: true }).waitFor();
  const landed = new URL(page.url());
  assert.equal(landed.searchParams.get("center"), "app");
  process.stdout.write(JSON.stringify({
    center: landed.searchParams.get("center"),
    context: landed.searchParams.get("context"),
    item: JSON.parse(landed.searchParams.get("item") ?? "null"),
    frames: await page.locator(".app-page iframe.dashboard-frame").count(),
  }));
} finally {
  await browser.close();
}
