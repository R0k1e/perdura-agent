import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { authenticateDashboard } from "./dashboardAuthentication.mjs";

// Switches the default model through Settings > Models and reports what the
// account usage card at the top of the section shows before and after, without
// navigating. The caller asserts on the reported observation.
const [baseUrl, nextDefaultModelId, locale = "en-US"] = process.argv.slice(2);
if (baseUrl === undefined || nextDefaultModelId === undefined) {
  throw new Error("defaultModelSwitchFlow: expected baseUrl and the model id to make default");
}

const captureDirectory = process.env.PERDURA_BROWSER_CAPTURE_DIR === undefined ? undefined : join(process.env.PERDURA_BROWSER_CAPTURE_DIR, locale);
const browser = await chromium.launch();
try {
  const page = underObservationBackstop(await browser.newPage({ locale, viewport: { width: 1440, height: 900 } }));
  const documentLoads = [];
  page.on("framenavigated", (frame) => { if (frame === page.mainFrame()) documentLoads.push(frame.url()); });
  const url = new URL("/dashboard/ui", baseUrl);
  url.searchParams.set("center", "settings");
  url.searchParams.set("section", "models");
  await page.goto(url.toString(), { waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);
  const card = page.locator(".settings-usage-strip");
  await card.waitFor({ state: "visible" });
  const readCard = () => card.evaluate((element) => ({
    supported: !element.classList.contains("is-unsupported"),
    plan: element.querySelector(".settings-usage-plan")?.textContent?.trim() ?? null,
  }));
  const before = await readCard();
  if (captureDirectory !== undefined) {
    await mkdir(captureDirectory, { recursive: true });
    await page.screenshot({ path: join(captureDirectory, "before-switch.png"), animations: "disabled" });
  }
  const loadsBeforeSwitch = documentLoads.length;
  const urlBeforeSwitch = page.url();
  const registry = page.locator(".settings-model-registry-surface");
  await registry.getByText(nextDefaultModelId, { exact: true }).first().click();
  const saved = page.waitForResponse((response) => response.request().method() === "PATCH" && new URL(response.url()).pathname === "/ui-api/v1/settings/instance");
  await registry.locator(".settings-model-detail-actions").getByRole("button", { name: locale === "zh-CN" ? "设为默认" : "Set as default", exact: true }).click();
  const savedStatus = (await saved).status();
  // The card follows the committed default on its own, through the projection
  // stream and a refetch, never a navigation. The wait ends when the card
  // changes; a card that never does fails the flow at the shared backstop
  // instead of reporting the card as it was.
  await page.waitForFunction(
    (initial) => {
      const element = document.querySelector(".settings-usage-strip");
      if (element === null) return false;
      const plan = element.querySelector(".settings-usage-plan")?.textContent?.trim() ?? null;
      return !element.classList.contains("is-unsupported") !== initial.supported || plan !== initial.plan;
    },
    before,
  );
  const after = await readCard();
  if (captureDirectory !== undefined) {
    await page.screenshot({ path: join(captureDirectory, "after-switch.png"), animations: "disabled" });
  }
  const defaultModels = await registry.locator(".settings-model-default-badge").evaluateAll((badges) => badges.map((badge) => badge.closest(".settings-model-list-item")?.querySelector("strong")?.textContent?.trim() ?? null));
  process.stdout.write(JSON.stringify({
    saved_status: savedStatus,
    before,
    after,
    navigated: documentLoads.length !== loadsBeforeSwitch || page.url() !== urlBeforeSwitch,
    default_models: defaultModels,
  }));
} finally {
  await browser.close();
}
