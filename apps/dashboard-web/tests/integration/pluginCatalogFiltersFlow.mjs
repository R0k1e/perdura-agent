import { authenticateDashboard } from "./dashboardAuthentication.mjs";
import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";

const [baseUrl] = process.argv.slice(2);
if (baseUrl === undefined) {
  throw new Error("pluginCatalogFiltersFlow: expected baseUrl");
}

const browser = await chromium.launch();
try {
  const context = underObservationBackstop(await browser.newContext({
    viewport: { width: 1440, height: 900 },
  }));
  const page = await context.newPage();
  const requestedPaths = [];
  page.on("response", (response) => {
    const url = new URL(response.url());
    if (url.pathname.startsWith("/ui-api/v1/")) {
      requestedPaths.push(`${response.status()} ${url.pathname}`);
    }
  });

  const url = new URL("/dashboard/ui", baseUrl);
  url.searchParams.set("center", "settings");
  url.searchParams.set("section", "plugins");
  url.searchParams.set("connection", "local");
  await page.goto(url.toString(), { waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);

  const exampleRow = page.locator(
    '.plugin-catalog-row[data-plugin-name="example-config"]',
  );
  await exampleRow.waitFor({ state: "visible" });
  const statusSegments = page.locator(".plugin-status-filter [data-filter-status]");
  const groups = page.locator('.plugin-catalog-list > [role="group"]');
  await statusSegments.first().waitFor({ state: "visible" });

  await exampleRow.click();
  await page.locator("#plugin-detail-heading").waitFor({
    state: "visible",
  });

  await page.locator(".plugin-package-details > summary").click();
  const actionLabels = await page
    .locator(".plugin-package-details .plugin-version-actions button")
    .evaluateAll((buttons) => buttons.map((button) => button.textContent?.trim() ?? ""));
  await page.locator(".plugin-detail-back").click();
  await statusSegments.first().waitFor({ state: "visible" });

  const statusOptionValues = await statusSegments.evaluateAll((segments) =>
    segments.map((segment) => segment.getAttribute("data-filter-status") ?? ""),
  );
  const groupTypes = await groups.evaluateAll((elements) =>
    elements.map((group) => group.getAttribute("data-plugin-type") ?? ""),
  );
  const exampleGroup = await exampleRow.evaluate(
    (row) => row.closest('[role="group"]')?.getAttribute("data-plugin-type") ?? "",
  );
  const headerAction = await page
    .locator(".plugin-settings-header .plugin-package-import")
    .innerText();

  // The uploaded package is the one package not bound at the Instance.
  await page.locator('[data-filter-status="disabled"]').click();
  await page.waitForFunction(
    () =>
      [...document.querySelectorAll(".plugin-catalog-row[data-plugin-name]")].map(
        (row) => row.getAttribute("data-plugin-name"),
      ).join(",") === "example-config",
  );

  const filteredNames = await page
    .locator(".plugin-catalog-row[data-plugin-name]")
    .evaluateAll((rows) =>
      rows.map((row) => row.getAttribute("data-plugin-name") ?? ""),
    );

  process.stdout.write(
    `${JSON.stringify({
      action_labels: actionLabels,
      example_group: exampleGroup,
      filtered_names: filteredNames,
      group_types: groupTypes,
      header_action: headerAction.trim(),
      requested_paths: requestedPaths,
      status_option_values: statusOptionValues,
    })}\n`,
  );
} finally {
  await browser.close();
}
