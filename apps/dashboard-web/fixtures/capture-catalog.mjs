import assert from "node:assert/strict";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { chromium } from "playwright";

const directory = process.argv[2];
if (directory === undefined) throw new Error("Pass the directory containing the built catalog.");
const url = pathToFileURL(path.resolve(directory, "index.html"));
const browser = await chromium.launch({ headless: true });
try {
  for (const width of [1440, 390]) {
    const page = await browser.newPage({ viewport: { width, height: 900 }, reducedMotion: "reduce" });
    const problems = [];
    page.on("pageerror", error => problems.push(error.message));
    page.on("request", request => {
      if (/^https?:/.test(request.url())) problems.push(request.url());
    });
    for (const theme of ["light", "dark"]) {
      url.searchParams.set("theme", theme);
      await page.goto(url.href);
      await page.locator(".catalog-pair").first().waitFor();
      await page.locator(".personal-inline-decision").waitFor();
      await page.evaluate(() => document.fonts.ready);
      const issues = await page.locator(".catalog-pair").evaluateAll(pairs => pairs.flatMap(pair => {
        const specimens = [...pair.querySelectorAll(".catalog-specimen")];
        const label = pair.querySelector("h2").textContent;
        const failures = [];
        const expectedCount = pair.classList.contains("catalog-product") ? 1 : 2;
        if (specimens.length !== expectedCount) failures.push(`${label}: missing specimen`);
        if (expectedCount === 2 && specimens.length === 2) {
          const [current, shared] = specimens.map(element => element.getBoundingClientRect());
          if (Math.abs(current.width - shared.width) > 1 || Math.abs(current.height - shared.height) > 1) {
            failures.push(`${label}: ${current.width}×${current.height} / ${shared.width}×${shared.height}`);
          }
        }
        if (specimens.some(element => element.scrollWidth > element.clientWidth + 1)) failures.push(`${label}: horizontal overflow`);
        return failures;
      }));
      const root = page.locator("#root");
      const height = await root.evaluate(element => element.scrollHeight);
      // The product reset normally clips #root to the viewport. Expand the
      // capture viewport so the whole offline catalog remains in one image.
      await page.setViewportSize({ width, height });
      await page.screenshot({ path: path.join(directory, `catalog-${width}-${theme}.png`), animations: "disabled" });
      assert.deepEqual(issues, [], `${width}px ${theme} layout comparisons`);
      assert.deepEqual(problems, [], `${width}px ${theme} offline runtime`);
      await page.setViewportSize({ width, height: 900 });
      const splitPanes = page.locator(".plugins-shell > .rail-detail-surface");
      for (const split of await splitPanes.all()) {
        const detail = split.locator(".rail-detail-pane--detail");
        // Plugin Settings adapts to its own container. The comparison gives
        // each plugin browser a narrow pane even in the wide catalog.
        await detail.waitFor({ state: "hidden" });
        await split.getByRole("button", { name: "文件索引插件" }).click();
        await detail.getByText("为采购工作区提供文件索引。").waitFor();
        await split.getByRole("button", { name: "返回列表" }).click();
        await detail.waitFor({ state: "hidden" });
      }
      await page.getByRole("button", { name: "深色预览" }).click();
      assert.notEqual(await page.locator(".catalog").getAttribute("data-catalog-theme"), theme);
      assert.deepEqual(problems, [], `${width}px ${theme} interaction runtime`);
    }
    await page.close();
  }
} finally {
  await browser.close();
}
