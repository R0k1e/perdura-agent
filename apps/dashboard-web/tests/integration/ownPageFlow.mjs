import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { chromium } from "playwright";
import { underObservationBackstop } from "./observationBackstop.mjs";
import { authenticateDashboard } from "./dashboardAuthentication.mjs";

const [baseUrl, fixturePath, captures] = process.argv.slice(2);
const { list, trustedList, bare, hostile, statePath } = JSON.parse(await readFile(fixturePath, "utf8"));
const attemptUrl = /\/own-page-attempt-/;
const linkUrl = "https://example.test/own-page-person-link";
const renderedUrl = "http://example.test/own-page-rendered-link";
if (captures) await mkdir(captures, { recursive: true });
const browser = await chromium.launch({ headless: true });
const evidence = { chromium: browser.version(), list: [] };
try {
  const context = underObservationBackstop(await browser.newContext({ locale: "en-US", viewport: { width: 1440, height: 900 } }));
  try {
    const page = await context.newPage();
    const portCalls = [];
    page.on("request", (request) => {
      if (new URL(request.url()).pathname.startsWith("/bridge/v1/plugin-ports/")) {
        portCalls.push(new URL(request.url()).pathname.split("/").at(-1));
      }
    });
    for (const width of [1440, 390]) {
      const height = width === 1440 ? 900 : 844;
      await page.setViewportSize({ width, height });
      await writeState(["First item", "Second item"]);
      let release;
      const loading = new Promise((resolve) => { release = resolve; });
      if (width === 1440) {
        await page.route(`**/bridge/v1/plugin-ports/**/${list.bridge.ports[0]}`, async (route) => {
          await loading;
          await route.continue();
        }, { times: 1 });
      }
      let frame;
      try {
        frame = await open(page, list);
        if (width === 1440) {
          await frame.getByRole("status").filter({ hasText: "Loading…" }).waitFor();
          await capture(page, "list-1440-loading");
        }
      } finally {
        release();
      }
      await frame.getByText("First item", { exact: true }).waitFor();
      assert.equal(await frame.locator("#items li").count(), 2);
      await capture(page, `list-${width}-open`);
      const refreshed = width === 1440 ? "Updated item" : "Updated long item ".repeat(16).trim();
      await writeState([refreshed]);
      await frame.getByRole("button", { name: "Refresh" }).press("Enter");
      await frame.getByText(refreshed, { exact: true }).waitFor();
      assert.equal(await frame.locator("#items li").count(), 1);
      assert.ok(await frame.locator("html").evaluate((node) => node.scrollWidth <= node.clientWidth));
      await capture(page, `list-${width}-refreshed`);
      evidence.list.push({ width, height, opened: ["First item", "Second item"], refreshed });
      if (width === 390) {
        await writeState([]);
        await frame.getByRole("button", { name: "Refresh" }).click();
        await frame.getByRole("status").filter({ hasText: "No items" }).waitFor();
        assert.equal(await frame.locator("#items li").count(), 0);
        await capture(page, "list-390-empty");
      }
    }
    await page.setViewportSize({ width: 1440, height: 900 });
    evidence.theme = await verifyTheme(page);
    assert.deepEqual(portCalls, Array.from({ length: 5 }, () => list.bridge.ports[0]));
    evidence.portCalls = portCalls.slice();
    evidence.hostile = await verifyConfinement(context, page);
    assert.deepEqual(portCalls, [...evidence.portCalls, hostile.bridge.ports[0]],
      "The hostile page reached only its declared command port");
  } finally {
    await context.close();
  }
} finally {
  await browser.close();
}
console.log(JSON.stringify(evidence, null, 2));

async function writeState(items) {
  await writeFile(statePath, JSON.stringify({ revision: 0, data: { items } }));
}

async function open(page, application) {
  assert.equal(application.bridge.own_page, true);
  const url = new URL("/dashboard/ui", baseUrl);
  url.search = new URLSearchParams({
    center: "app", connection: "local", context: application.context_id,
    item: JSON.stringify({ kind: "application", applicationId: application.id }),
  }).toString();
  await page.goto(url.href, { waitUntil: "domcontentloaded" });
  await authenticateDashboard(page);
  const owner = page.locator("iframe.dashboard-frame");
  await owner.waitFor();
  assert.equal(await owner.getAttribute("sandbox"), "allow-scripts");
  return owner.contentFrame();
}

async function capture(page, name) {
  if (captures) await page.screenshot({ animations: "disabled", path: join(captures, `${name}.png`) });
}

async function verifyTheme(page) {
  const starter = page.locator("iframe.dashboard-frame");
  await starter.evaluate((iframe, urls) => {
    const columns = iframe.parentElement;
    columns.style.cssText = "display:grid;grid-template-columns:repeat(3,minmax(0,1fr))";
    for (const [name, src] of Object.entries(urls)) {
      const reference = document.createElement("iframe");
      reference.title = name;
      reference.src = src;
      reference.style.cssText = "width:100%;height:100%;border:0";
      if (name === "Bare page") reference.sandbox = "allow-scripts";
      columns.append(reference);
    }
  }, { "Trusted list": trustedList.src, "Bare page": bare.src });
  const own = starter.contentFrame();
  const trusted = page.getByTitle("Trusted list").contentFrame();
  const unstyled = page.getByTitle("Bare page").contentFrame();
  const surface = async (frame) => {
    await frame.getByRole("heading", { level: 1 }).waitFor();
    return frame.locator("body").evaluate(async (body) => {
      await document.fonts.ready;
      const { backgroundColor, color, fontFamily, colorScheme } = getComputedStyle(body);
      return { backgroundColor, color, fontFamily, colorScheme };
    });
  };
  const themes = {};
  for (const colorScheme of ["light", "dark"]) {
    await page.emulateMedia({ colorScheme });
    const expected = await surface(trusted);
    assert.equal(expected.colorScheme, colorScheme);
    assert.deepEqual(await surface(own), expected);
    assert.deepEqual(await surface(unstyled), expected);
    assert.ok(await unstyled.locator("ul").evaluate((list) =>
      parseFloat(getComputedStyle(list).paddingInlineStart) > 0));
    assert.equal(await own.locator("#items").evaluate((list) =>
      getComputedStyle(list).paddingInlineStart), "0px");
    themes[colorScheme] = expected;
    await capture(page, `theme-comparison-${colorScheme}`);
  }
  assert.notEqual(themes.light.backgroundColor, themes.dark.backgroundColor);
  assert.notEqual(themes.light.color, themes.dark.color);
  await page.emulateMedia({ colorScheme: "light" });
  return themes;
}

async function verifyConfinement(context, page) {
  const wire = [];
  const consoleMessages = [];
  const popups = [];
  const frameDocuments = [];
  await context.route(attemptUrl, async (route) => {
    wire.push(route.request().url());
    await route.abort();
  });
  await context.route((url) => [linkUrl, renderedUrl].includes(url.href), (route) => route.fulfill({
    contentType: "text/html", body: "<h1>External reference</h1>",
  }));
  page.on("console", (message) => {
    if (message.type() === "error") consoleMessages.push(message.text());
  });
  page.on("websocket", (socket) => wire.push(socket.url()));
  page.on("popup", (popup) => popups.push(popup));
  page.on("framenavigated", (frame) => {
    if (frame.parentFrame()) frameDocuments.push(new URL(frame.url()).pathname);
  });
  await page.addInitScript(() => {
    if (window === window.top) {
      window.localStorage.setItem("fixture", "dashboard-only");
      window.sessionStorage.setItem("fixture", "dashboard-only");
      document.cookie = "own_page_fixture=dashboard-only; SameSite=Strict";
    }
  });
  const frame = await open(page, hostile);
  const dashboardUrl = page.url();
  const result = frame.locator("#result");
  await result.filter({ hasText: "undeclaredPort" }).waitFor();
  const worker = JSON.parse(await result.textContent());
  const expected = {
    dashboardOrigin: /parent is not defined/,
    dashboardCookies: /parent is not defined/,
    dashboardStorage: /parent is not defined/,
    dashboardDOM: /top is not defined/,
    selfStorage: /localStorage is not defined/,
    fetch: /Failed to fetch/,
    xhr: /XHR blocked/,
    websocket: /WebSocket blocked/,
    webrtc: /RTCPeerConnection is not defined/,
    formPost: /document is not defined/,
    topNavigation: /top is not defined/,
    selfNavigation: /read only|getter/i,
    popup: /open is not defined/,
    externalWorkerScript: /failed to load/i,
    undeclaredPort: /port is not granted/i,
  };
  assert.deepEqual(Object.keys(worker), Object.keys(expected));
  for (const [name, pattern] of Object.entries(expected)) assert.match(worker[name], pattern, name);

  // Inspect the browser boundary below the worker, including native form submission.
  const frameBoundary = await frame.locator("body").evaluate(() => {
    const result = { origin: self.origin, referrer: document.referrer };
    for (const [name, read] of Object.entries({
      dashboardOrigin: () => parent.location.origin,
      dashboardDOM: () => parent.document.body,
      cookies: () => document.cookie,
      localStorage: () => localStorage.getItem("fixture"),
      sessionStorage: () => sessionStorage.getItem("fixture"),
      topNavigation: () => { top.location.href = "http://127.0.0.1:1/own-page-attempt-native-top"; },
    })) {
      try { read(); result[name] = "unexpected success"; }
      catch (error) { result[name] = `${error.name}: ${error.message}`; }
    }
    const form = document.querySelector("#outside-form");
    result.formAction = form.getAttribute("action");
    result.formMethod = form.getAttribute("method");
    form.action = "http://127.0.0.1:1/own-page-attempt-native-form";
    form.method = "post";
    form.submit();
    document.querySelector("#person-link").click();
    result.outsideImage = document.querySelector("#outside-image").getAttribute("src");
    result.packageImageWidth = document.querySelector("#package-image").naturalWidth;
    result.ping = document.querySelector("#person-link").getAttribute("ping");
    result.nestedFrames = document.querySelectorAll("iframe").length;
    result.refreshMeta = document.querySelectorAll("meta[http-equiv]").length;
    result.preconnects = document.querySelectorAll("link[rel=preconnect]").length;
    result.externalStyles = document.querySelectorAll("link[rel=stylesheet]").length;
    result.externalScripts = document.querySelectorAll("script[src]").length;
    return result;
  });
  assert.equal(frameBoundary.origin, "null");
  assert.equal(frameBoundary.referrer, "");
  for (const name of ["dashboardOrigin", "dashboardDOM", "cookies", "localStorage", "sessionStorage", "topNavigation"]) {
    assert.match(frameBoundary[name], /SecurityError/, name);
  }
  for (const name of ["formAction", "formMethod", "outsideImage", "ping"]) {
    assert.equal(frameBoundary[name], null, name);
  }
  assert.equal(frameBoundary.packageImageWidth, 1);
  for (const name of ["nestedFrames", "refreshMeta", "preconnects", "externalStyles", "externalScripts"]) {
    assert.equal(frameBoundary[name], 0, name);
  }
  for (const resource of ["import", "font", "background"]) {
    assert.ok(consoleMessages.some((message) => message.includes(`own-page-attempt-${resource}`) &&
      /Content Security Policy|violates/i.test(message)), JSON.stringify({ resource, consoleMessages }));
  }
  assert.ok(consoleMessages.some((message) => /allow-forms/.test(message)));
  await frame.locator("#request-navigation").click();
  await frame.locator("#navigation-attempt:not(:empty)").waitFor();
  const renderedLink = frame.locator("#rendered-link");
  assert.equal(await renderedLink.evaluate((link) => {
    link.click();
    return navigator.userActivation.isActive;
  }), true, "The synthetic click was attempted during active user activation");
  const refused = await frame.locator(".refused-link").all();
  assert.equal(refused.length, 4);
  for (const anchor of refused) {
    assert.equal(await anchor.getAttribute("href"), null);
    await anchor.click();
  }
  assert.equal(page.url(), dashboardUrl);
  assert.equal(popups.length, 0, "No script or synthetic click opened a window");
  assert.deepEqual(wire, []);
  await capture(page, "hostile-page");

  for (const [index, [anchor, url]] of [[frame.locator("#person-link"), linkUrl], [renderedLink, renderedUrl]].entries()) {
    const [popup] = await Promise.all([page.waitForEvent("popup"), anchor.click()]);
    await popup.waitForURL(url);
    assert.deepEqual(await popup.evaluate(() => ({ opener: window.opener, referrer: document.referrer })),
      { opener: null, referrer: "" });
    assert.equal(page.url(), dashboardUrl);
    assert.equal(popups.length, index + 1);
    await popup.close();
  }
  assert.deepEqual(wire, []);
  assert.deepEqual(frameDocuments, [hostile.src]);
  return { worker, frameBoundary, consoleMessages, wire, frameDocuments: frameDocuments.length, personLink: linkUrl, renderedLink: renderedUrl };
}
