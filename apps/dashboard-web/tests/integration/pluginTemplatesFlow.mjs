import assert from "node:assert/strict";
import { mkdir, readFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";

const [baseUrl, manifestPath, captures] = process.argv.slice(2);
const applications = JSON.parse(await readFile(manifestPath, "utf-8"));
const fixtureUrl = new URL("/template-fixture", baseUrl).href;
if (captures) await mkdir(captures, { recursive: true });

const browser = await chromium.launch({ headless: true });
try {
  for (const [template, sizedApps] of Object.entries(applications)) {
    for (const [size, application] of Object.entries(sizedApps)) {
      const width = Number(size);
      const page = underObservationBackstop(await browser.newPage({
        viewport: { width, height: width === 1440 ? 900 : 844 },
        hasTouch: true,
      }));
      try {
        await verify(page, template, application, width);
      } finally {
        await page.close();
      }
    }
  }
} finally {
  await browser.close();
}

async function verify(page, template, { src, bridge, native }, width) {
  console.log(`Verifying ${template} at ${width}px`);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(message.text());
  });
  await page.addInitScript(({ fixtureUrl, bridge }) => {
    if (location.href !== fixtureUrl) return;
    window.addEventListener("message", async ({ source, data, origin }) => {
      if (source !== document.querySelector("iframe").contentWindow ||
          origin !== location.origin) return;
      if (data?.type === "perdura.open-external") {
        window.openedUrl = data.url;
        return;
      }
      if (data?.type !== "perdura.port.call") return;
      const reply = (result) => source.postMessage({
        type: "perdura.port.result", id: data.id, ...result,
      }, origin);
      if (window.fixtureState === "loading") return;
      if (window.fixtureState === "hold") {
        await new Promise((resolve) => { window.releaseCall = resolve; });
      }
      if (window.fixtureState === "error") {
        reply({ ok: false, problem: { message: "The App command exited with an error." } });
        return;
      }
      if (!bridge.ports.includes(data.port)) throw new Error("Unexpected port");
      const response = await fetch(
        `/bridge/v1/plugin-ports/${bridge.token}/${encodeURIComponent(data.port)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data.payload),
        },
      );
      if (!response.ok) throw new Error(`Plugin port returned ${response.status}`);
      const result = await response.json();
      if (result.items) {
        if (window.fixtureState === "empty") result.items = [];
        if (window.fixtureState === "long") {
          result.items = Array.from({ length: 80 }, (_, i) => ({
            title: `Row ${i + 1} ${"northwind-access-review-".repeat(7)}`,
            details: ["Awaiting review", "Second fact", "Third fact"],
            url: "javascript:alert(1)",
          }));
        }
      } else {
        if (window.fixtureState === "empty") result.data.todos = [];
        if (window.fixtureState === "long") {
          result.data.todos[0].title = "northwind-access-review-".repeat(7);
        }
      }
      reply({ ok: true, result });
    });
  }, { fixtureUrl, bridge });
  await page.route(fixtureUrl, (route) => route.fulfill({
    contentType: "text/html",
    body: '<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><title>Plugin app fixture</title></head><body style="margin:0"></body></html>',
  }));
  await page.goto(fixtureUrl);
  await page.addStyleTag({ url: new URL("/dashboard/theme.css", baseUrl).href });
  const dashboardBody = await page.locator("body").evaluate(bodyTypography);
  const dashboardWeight = await page.locator("body").evaluate((body) =>
    getComputedStyle(body).getPropertyValue("--weight-regular").trim());
  const mount = (state = "data") => page.evaluate(({ src, state }) => {
    window.fixtureState = state;
    const frame = document.createElement("iframe");
    frame.title = "Plugin app";
    frame.style.cssText = "width:100%;height:100dvh;border:0;display:block";
    frame.src = src;
    document.body.replaceChildren(frame);
  }, { src, state });

  const frame = page.frameLocator("iframe");
  const open = async () => {
    await mount();
    await frame.locator(".app-page > #content").waitFor();
  };
  const saved = () => frame.locator("#status[data-save-state='saved']").waitFor();
  const capture = async (suffix = "") => {
    assert.ok(await frame.locator("html").evaluate((node) => node.scrollWidth <= node.clientWidth));
    if (captures) await page.screenshot({ animations: "disabled", path: join(captures, `${template}-${width}${suffix}.png`) });
  };
  const sortableDrag = (input, listHeight) => async () => {
    const slot = frame.locator(".drag-ghost");
    const copy = frame.locator(".sortable-fallback");
    await copy.waitFor();
    assert.equal(await slot.count(), 1);
    assert.ok(await slot.evaluate((row) =>
      [...row.children].every((child) => getComputedStyle(child).visibility === "hidden")));
    assert.ok(await copy.evaluate((row) => getComputedStyle(row).position === "fixed"));
    assert.ok(Math.abs((await slot.boundingBox()).height - (await copy.boundingBox()).height) <= 1);
    if (listHeight !== undefined) {
      const list = await frame.locator("#todos").boundingBox();
      assert.ok(Math.abs(list.height - listHeight) <= 1);
    }
    await capture(`-drag-${input}`);
  };
  await open();
  assert.deepEqual(
    await frame.locator("body").evaluate(bodyTypography),
    dashboardBody,
    `${template} at ${width}px uses Dashboard body typography`,
  );
  assert.equal(
    await frame.locator("body").evaluate((body) =>
      getComputedStyle(body).getPropertyValue("--wa-font-weight-body").trim()),
    dashboardWeight,
    `${template} at ${width}px uses the Dashboard regular weight in Web Awesome`,
  );
  await capture();

  if (template === "glance") {
    const list = frame.locator("#todos");
    const row = (key) => list.locator(`[data-id="${key}"]`);
    const ids = () => list.locator("[data-id]").evaluateAll((rows) => rows.map((entry) => entry.dataset.id));
    const { height } = await list.boundingBox();
    await drag(page, row("review").locator(".grip"), row("clinic"), {
      edge: 0.1, alignHandle: true, active: sortableDrag("mouse", height),
    });
    assert.deepEqual(await ids(), ["travel", "review", "clinic"]);
    await drag(page, row("travel").locator(".grip"), row("clinic"), {
      edge: 0.9, alignHandle: true, touch: true, active: sortableDrag("touch", height),
    });
    assert.deepEqual(await ids(), ["review", "clinic", "travel"]);
    await row("travel").locator(".grip").press("ArrowUp");
    assert.deepEqual(await ids(), ["review", "travel", "clinic"]);
    await capture("-keyboard");
    await saved();
    await open();
    assert.deepEqual(await ids(), ["review", "travel", "clinic"]);

    await frame.locator("#show-all").click();
    await frame.locator("#schedule dialog[open]").waitFor();
    assert.equal(await frame.locator("#schedule-items li").count(), 2);
    await capture("-drawer");
    await page.keyboard.press("Escape");
    await frame.locator("#schedule dialog[open]").waitFor({ state: "detached" });
    await row("travel").locator("wa-button").click();
    await saved();
    assert.deepEqual(await ids(), ["review", "clinic"]);
    await frame.locator("#undo").click();
    await saved();
    await open();
    assert.deepEqual(await ids(), ["review", "travel", "clinic"]);
    if (width === 390) {
      for (const state of ["empty", "error", "loading", "long"]) {
        await mount(state);
        const selector = { empty: "#empty", error: "#retry", loading: "#status", long: "#todos li" };
        await frame.locator(selector[state]).first().waitFor();
        await capture(`-${state}`);
      }
    }
  }

  if (template === "manage") {
    const column = (key) => frame.locator(`[data-sort-list="${key}"]`);
    const grip = (key) => frame.locator(`[data-id="${key}"] .grip`);
    const ids = (key) => column(key).locator("[data-id]").evaluateAll((rows) => rows.map((row) => row.dataset.id));
    await grip("strength").press("ArrowLeft");
    assert.deepEqual(await ids("done"), []);
    await drag(page, grip("bike"), column("done"), { active: sortableDrag("mouse") });
    assert.deepEqual(await ids("done"), ["bike"]);
    await drag(page, grip("bike"), column("later").locator("[data-id=core]"), {
      edge: 0.85,
      steps: 8,
      touch: true,
      scroll: width === 390,
      active: sortableDrag("touch"),
    });
    assert.deepEqual(await ids("later"), ["core", "bike"]);
    await grip("strength").press("ArrowRight");
    await capture("-keyboard");
    await saved();
    await open();

    const view = (key) => frame.locator(`[data-cal-view="${key}"]`);
    await view("timeGridWeek").click();
    await frame.locator(".fc-timeGridWeek-view").waitFor();
    await view("timeGridDay").click();
    await frame.locator(".fc-timeGridDay-view").waitFor();
    await view("dayGridMonth").click();
    const session = frame.locator("[data-event-id=jog]");
    const destination = frame.locator(".fc-daygrid-day[data-date='2026-11-21']");
    const intermediate = frame.locator(".fc-daygrid-day[data-date='2026-11-19']");
    const calendarDrag = (input) => async () => {
      await frame.locator(".fc-event-dragging").waitFor();
      await capture(`-calendar-drag-${input}`);
    };
    await drag(page, session, intermediate, { calendar: true, active: calendarDrag("mouse") });
    await intermediate.locator("[data-event-id=jog]").waitFor();
    await drag(page, session, destination, { touch: true, calendar: true, active: calendarDrag("touch") });
    await destination.locator("[data-event-id=jog]").waitFor();
    await saved();
    await open();
    assert.deepEqual(await ids("later"), ["core", "bike"]);
    assert.deepEqual(await ids("done"), ["strength"]);
    await frame.locator("#board").scrollIntoViewIfNeeded();
    await capture("-board");
    await frame.locator("#chart").scrollIntoViewIfNeeded();
    await capture("-chart");
    await destination.locator("[data-event-id=jog]").waitFor();
    await frame.locator("wa-details summary").click();
    await frame.locator("wa-details[open]").waitFor();
  }

  if (template === "tool") {
    const amount = frame.locator("#amount input");
    const result = frame.locator("#result");
    await amount.fill("");
    await frame.locator("#result[data-state=empty]").waitFor();
    await amount.fill("two");
    await frame.locator("#result[data-state=error]").waitFor();
    await amount.fill("2");
    await frame.locator("#swap").click();
    await saved();
    const converted = await result.textContent();
    await open();
    assert.equal(await amount.inputValue(), "2");
    assert.equal(await result.textContent(), converted);
  }
  if (template === "list") {
    const refresh = frame.getByRole("button", { name: "Refresh" });
    const overview = frame.getByRole("link", { name: "Project overview" });
    await overview.waitFor();
    assert.equal(await frame.locator("#items li").count(), 2);
    assert.equal(await frame.getByText("Ready to review").count(), 1);
    await frame.getByText("No update yet").waitFor();
    await page.keyboard.press("Tab");
    assert.equal(await frame.locator("#actions wa-button:focus-within").count(), 1);
    if (!native) await page.evaluate(() => { window.fixtureState = "hold"; });
    await page.keyboard.press("Enter");
    if (!native) {
      await frame.getByRole("status").filter({ hasText: "Running Refresh…" }).waitFor();
      assert.equal(await frame.locator("#actions wa-button[data-port]").getAttribute("aria-disabled"), "true");
      await overview.waitFor();
      await page.waitForFunction(() => window.releaseCall instanceof Function);
      await capture("-running");
      await page.evaluate(() => window.releaseCall());
    }
    const timestamp = frame.locator("time[datetime]:visible");
    await timestamp.waitFor();
    assert.ok(Date.parse(await timestamp.getAttribute("datetime")) > 0);
    await capture("-refreshed");

    if (!native) {
      const updated = await timestamp.getAttribute("datetime");
      await page.evaluate(() => { window.fixtureState = "error"; });
      await refresh.click();
      await frame.getByRole("alert").filter({ hasText: "The App command exited with an error." }).waitFor();
      assert.equal(await timestamp.getAttribute("datetime"), updated);
      await overview.waitFor();
      await capture("-error");
      await overview.focus();
      await page.keyboard.press("Enter");
      await page.waitForFunction(() => window.openedUrl === "https://example.com/");

      for (const [state, target] of [
        ["empty", frame.getByText("No items to show.")],
        ["long", frame.getByRole("heading", { name: /^Row 80 / })],
      ]) {
        await page.evaluate((state) => { window.fixtureState = state; }, state);
        await refresh.click();
        await target.waitFor();
        assert.equal(await frame.getByRole("alert").textContent(), "");
        if (state === "long") {
          assert.equal(await frame.locator("#items li").count(), 80);
          assert.equal(await frame.locator("#items a").count(), 0);
        }
        await capture(`-${state}`);
      }
      await mount("loading");
      await frame.getByRole("status").filter({ hasText: "Loading…" }).waitFor();
      await capture("-loading");
    }
  }
  assert.deepEqual(errors, [], `${template} at ${width}`);
}

function bodyTypography(body) {
  const { color, fontFamily, fontSize, fontWeight } = getComputedStyle(body);
  return { color, fontFamily, fontSize, fontWeight };
}

async function drag(page, source, target, {
  edge = 0.5, steps = 15, touch = false, calendar = false, scroll = false, alignHandle = false, active,
} = {}) {
  await source.scrollIntoViewIfNeeded();
  await target.scrollIntoViewIfNeeded();
  const from = await source.boundingBox();
  const to = await target.boundingBox();
  const x = from.x + from.width / 2;
  const y = from.y + from.height / 2;
  let endX = alignHandle ? x + 8 : to.x + to.width / 2;
  let endY = to.y + to.height * edge;
  if (!touch) {
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(endX, endY, { steps });
    await active?.();
    await page.mouse.up();
    return;
  }
  const cdp = await page.context().newCDPSession(page);
  const dispatch = (type, touchPoints) => cdp.send("Input.dispatchTouchEvent", { type, touchPoints });
  try {
    await dispatch("touchStart", [{ x, y }]);
    if (calendar) {
      await source.page().waitForFunction(() =>
        document.querySelector("iframe").contentDocument.querySelector(".fc-event-selected"));
    }
    if (scroll) {
      await dispatch("touchMove", [{ x: x - 12, y }]);
      const scrolled = await target.evaluate((node) => {
        const viewport = node.ownerDocument.defaultView;
        const before = viewport.scrollY;
        viewport.scrollBy(0, before > 120 ? -90 : 90);
        return viewport.scrollY !== before;
      });
      assert.ok(scrolled, "The board viewport scrolls during a touch drag");
      const movedTarget = await target.boundingBox();
      endX = movedTarget.x + movedTarget.width / 2;
      endY = movedTarget.y + movedTarget.height * edge;
    }
    for (let step = 1; step <= steps; step++) {
      await dispatch("touchMove", [{ x: x + (endX - x) * step / steps, y: y + (endY - y) * step / steps }]);
    }
    await active?.();
    await dispatch("touchEnd", []);
  } finally {
    await cdp.detach();
  }
}
