import { inlineStylesheet } from "../../scripts/inline-stylesheet.mjs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type Page } from "playwright";
import { afterAll, beforeAll } from "vitest";

// The one helper every layout suite resolves through.
//
// A layout assertion is only worth what the cascade behind it is worth. A suite
// that hand-picks two or three stylesheets is asserting about a page that does
// not exist: the rule that breaks it may live in a file it did not pick, and
// the cascade order it produces is not the shipped one. So the barrel is
// inlined in its declared order, and the browser lifecycle is owned here rather
// than repeated — and drifted — per suite.

/**
 * Which shipped stylesheet a page resolves against. The application serves the
 * barrel; a Plugin iframe is served the packaged theme, which the build emits
 * as the token authority followed by the Plugin primer. Both are artifacts this
 * repository ships, and neither is composed by hand anywhere else.
 */
export type ShippedStylesheet = "app" | "plugin-theme";

// Resolved as a path, not `new URL(name, import.meta.url)`: a jsdom suite's
// global `URL` resolves a relative name against the document base instead.
function stylesheetPath(name: string): string {
  return resolve(dirname(fileURLToPath(import.meta.url)), name);
}

export function shippedStylesheet(surface: ShippedStylesheet = "app"): string {
  return inlineStylesheet(stylesheetPath(surface === "plugin-theme" ? "plugin-index.css" : "index.css"));
}

export type StyledPageViewport = Readonly<{ height: number; width: number }>;

export type StyledPageOptions = Readonly<{
  /**
   * Sizing the fixture itself needs — a harness width, a stubbed pane height.
   * Appended after the shipped stylesheet, so it can size the scaffold without
   * standing in for any rule the application declares.
   */
  harnessStyles?: string;
  /**
   * Render with a coarse pointer, independently of viewport. A rule that asks
   * what is doing the pointing cannot be exercised by size alone, and the two
   * are only separable here: every device preset couples them.
   *
   * Deliberately not `isMobile`. That option moves the layout viewport to 980px
   * whatever `viewport` says, because these fixtures carry no viewport meta tag
   * and `setContent` adds none — so a suite asking for 390px would silently
   * measure 980px.
   */
  hasTouch?: boolean;
  markup: string;
  /** Defaults to the application barrel. */
  stylesheet?: ShippedStylesheet;
  viewport: StyledPageViewport;
}>;

/**
 * Register the shared browser for one suite and return its renderer. Call at
 * describe scope; the returned function opens a page with the shipped
 * stylesheet already applied to the given markup.
 */
export function useStyledPage(): (options: StyledPageOptions) => Promise<Page> {
  let browser: Browser | null = null;
  let page: Page | null = null;

  beforeAll(async () => {
    browser = await chromium.launch({ headless: true });
  });

  afterAll(async () => {
    await page?.close();
    await browser?.close();
  });

  return async ({
    harnessStyles = "",
    hasTouch = false,
    markup,
    stylesheet = "app",
    viewport,
  }) => {
    if (browser === null) {
      throw new Error(
        "useStyledPage: the shared browser is not open; call useStyledPage() at "
        + "describe scope so its beforeAll hook runs before the first render",
      );
    }
    await page?.close();
    const next = await browser.newPage({ hasTouch, viewport });
    await next.setContent(
      `<style>${shippedStylesheet(stylesheet)}\n${harnessStyles}</style>${markup}`,
    );
    page = next;
    return next;
  };
}

