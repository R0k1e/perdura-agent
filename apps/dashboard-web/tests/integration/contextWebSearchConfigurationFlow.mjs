import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { authenticateDashboard } from "./dashboardAuthentication.mjs";

const [baseUrl, contextId] = process.argv.slice(2);
if (baseUrl === undefined || contextId === undefined) {
  throw new Error("contextWebSearchConfigurationFlow: expected baseUrl and contextId");
}

const browser = await chromium.launch();
try {
  const page = underObservationBackstop(await browser.newPage({ locale: "en-US", viewport: { width: 1440, height: 900 } }));
  const mutations = [];
  const configurationAttempts = [];
  let lostConfigurationResponse = false;
  await page.route(`**/contexts/${contextId}/plugins/tool-web/config`, async (route) => {
    const request = route.request();
    if (request.method() !== "PATCH") {
      await route.continue();
      return;
    }
    configurationAttempts.push({ expected_revision: request.postDataJSON().expected_revision, idempotency_key: request.headers()["idempotency-key"] });
    if (!lostConfigurationResponse) {
      const committed = await route.fetch();
      if (committed.status() !== 200) throw new Error(`contextWebSearchConfigurationFlow: first configuration save failed ${await committed.text()}`);
      lostConfigurationResponse = true;
      await route.abort("failed");
      return;
    }
    await route.continue();
  });
  page.on("response", (response) => {
    const request = response.request();
    const path = new URL(response.url()).pathname;
    if (request.method() === "PATCH" && (path.includes("/secrets/") || path.endsWith("/tool-web/config"))) {
      const body = request.postDataJSON();
      mutations.push({ path, status: response.status(), expected_revision: body.expected_revision ?? null });
    }
  });
  const url = new URL("/dashboard/ui", baseUrl);
  for (const [key, value] of Object.entries({ center: "work", connection: "local", context: contextId, page: "settings", section: "plugins" })) {
    url.searchParams.set(key, value);
  }
  await page.goto(url.toString(), { waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);
  await page.locator('.plugin-catalog-row[data-plugin-name="tool-web"]').click();
  const editor = page.locator('[data-plugin-config-editor="web_search"]');
  await editor.waitFor({ state: "visible" });
  await editor.getByRole("radio", { name: "tavily", exact: true }).check();
  await editor.getByLabel("Tavily API key", { exact: true }).fill("local-editor-tavily");
  await editor.getByLabel("Jina API key", { exact: true }).fill("local-editor-jina");
  const capture = async (state) => {
    const directory = process.env.PERDURA_BROWSER_CAPTURE_DIR;
    if (directory === undefined) return;
    await mkdir(directory, { recursive: true });
    await page.evaluate(() => document.fonts.ready);
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await page.locator('section[aria-labelledby="plugin-owner-settings-heading"]').evaluate((section) => section.scrollIntoView({ block: "start" }));
      await page.screenshot({ path: join(directory, `${state}-${width}.png`), animations: "disabled" });
    }
    await page.setViewportSize({ width: 1440, height: 900 });
  };
  await capture("context-web-search-draft");
  await page.getByRole("button", { name: "Save configuration", exact: true }).click();
  await page.getByRole("button", { name: "Reload configuration", exact: true }).waitFor({ state: "visible" });
  await capture("context-web-search-save-response-lost");
  const saved = page.waitForResponse((response) => new URL(response.url()).pathname.endsWith("/tool-web/config") && response.request().method() === "PATCH");
  await page.getByRole("button", { name: "Save configuration", exact: true }).click();
  const response = await saved;
  if (response.status() !== 200) {
    throw new Error(`contextWebSearchConfigurationFlow: config save failed status=${response.status()} body=${await response.text()}`);
  }
  await page.getByRole("button", { name: "Save configuration", exact: true }).waitFor({ state: "visible" });
  await capture("context-web-search-saved");
  process.stdout.write(`${JSON.stringify({ mutations, configuration_attempts: configurationAttempts })}\n`);
} finally {
  await browser.close();
}
