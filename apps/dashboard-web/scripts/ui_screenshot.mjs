import { mkdir, writeFile } from "node:fs/promises";
import { chromium } from "playwright";

// Usage: npm run screenshot -- <base> <outDir> '[[name,path],…]' '{"width":1440,"height":900}'
const base = process.argv[2];
const outDir = process.argv[3];
const routesJson = process.argv[4];

if (base === "--help" || base === "-h" || routesJson === undefined) {
  console.log("Usage: npm run screenshot -- <base> <outDir> '[[name,path],…]' [optionsJson]");
  process.exit(0);
}

const routes = JSON.parse(routesJson);
const options = process.argv[5] === undefined ? { width: 1440, height: 900 } : JSON.parse(process.argv[5]);
if (typeof options !== "object" || options === null || Array.isArray(options)) throw new Error("Capture options must be an object");
const viewport = { width: options.width, height: options.height };
const { locale, openAgent = false, editGoal = false, permissionDomain, settingsGroup } = options;
if (permissionDomain !== undefined && !["file", "network", "tool"].includes(permissionDomain)) throw new Error("Unknown permission domain");
if (settingsGroup !== undefined && settingsGroup !== "diagnostics-capture") throw new Error("Unknown capture settings group");
if (locale !== undefined && !["en-US", "zh-CN"].includes(locale)) throw new Error("locale must be en-US or zh-CN");
if ([openAgent, editGoal].some((value) => typeof value !== "boolean")) throw new Error("Capture action options must be boolean");
if (!Number.isInteger(viewport.width) || !Number.isInteger(viewport.height) || viewport.width <= 0 || viewport.height <= 0) throw new Error("A positive viewport width and height are required");

await mkdir(outDir, { recursive: true });

const browser = await chromium.launch();
const page = await browser.newPage({ viewport, ...(locale === undefined ? {} : { locale }) });
for (const [name, path] of routes) {
  await page
    .goto(`${base}${path}`, { waitUntil: "domcontentloaded" })
    .catch((e) => console.log(name, "goto:", e.message));
  await page.evaluate(() => document.fonts.ready);
  await page.waitForTimeout(1200);
  if (openAgent) {
    const toggle = page.locator(".agent-panel-toggle");
    if (await toggle.count() > 0) await toggle.click();
  }
  if (permissionDomain !== undefined) {
    const labels = locale === "zh-CN" ? { file: "文件", network: "网络", tool: "工具" } : { file: "File", network: "Network", tool: "Tool" };
    const domain = page.locator(".context-permission-domains").getByRole("button", { name: labels[permissionDomain], exact: true });
    if (await domain.getAttribute("aria-pressed") !== "true") await domain.click();
  }
  if (settingsGroup !== undefined) await page.locator(`#settings-group-${settingsGroup}`).scrollIntoViewIfNeeded();
  if (editGoal) {
    await page.getByRole("button", { name: locale === "zh-CN" ? "工作操作" : "Work actions" }).click();
    await page.getByRole("menuitem", { name: locale === "zh-CN" ? "编辑指令" : "Edit instructions" }).click();
  }
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await page.evaluate(async () => {
    await Promise.all(document.getAnimations().filter((animation) => animation.effect?.getComputedTiming().iterations !== Infinity).map((animation) => animation.finished.catch(() => undefined)));
  });
  if (openAgent) await page.waitForFunction(() => {
    const sidebar = document.querySelector(".personal-product-sidebar");
    if (sidebar === null || getComputedStyle(sidebar).position !== "fixed") return true;
    return getComputedStyle(sidebar).visibility === "hidden" && sidebar.getBoundingClientRect().right <= 1;
  });
  await page.screenshot({ path: `${outDir}/${name}.png` });
  await writeFile(`${outDir}/${name}.geometry.json`, JSON.stringify(await page.evaluate(() => ({
    width: innerWidth, scrollX, rootWidth: document.documentElement.scrollWidth,
    elements: [".personal-product-shell", ".personal-product-main", ".personal-product-workarea", ".personal-product-content", ".product-page", ".product-page-canvas", ".personal-work-navigation", ".personal-work-progress", ".agent-panel", ".personal-product-sidebar"].map((selector) => {
      const node = document.querySelector(selector);
      if (node === null) return { selector, missing: true };
      const rect = node.getBoundingClientRect(); const style = getComputedStyle(node);
      return { selector, x: rect.x, right: rect.right, width: rect.width, scrollWidth: node.scrollWidth, scrollLeft: node.scrollLeft, overflowX: style.overflowX, marginLeft: style.marginLeft, display: style.display, visibility: style.visibility };
    }),
  })), null, 2));
  console.log("shot", name, page.url());
}
await browser.close();
