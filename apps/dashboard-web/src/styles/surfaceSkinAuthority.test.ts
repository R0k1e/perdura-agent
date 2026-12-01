// @vitest-environment node

import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";
import { Row, Stack } from "@/primitives/StyleUtilities";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "./testUtils";

// A surface is skinned by the rule that owns it, or it is skinned by whichever
// second authority happens to score higher — and the difference is invisible to
// every assertion except one that asks a browser what the shipped cascade did.
//
// The claim below was a defect, and could not be read off a stylesheet: the
// app notice tray declares an opaque surface. A same-specificity rule from a
// stylesheet imported later declared a 12% wash, so the toast let the page
// through. Nothing about either declaration is wrong on its own; only the
// resolved cascade shows which one paints.
//
// This suite previously also guarded the timezone control's inline search-icon
// and caret room against a descendant rule keyed on the control's host
// outscoring the component's own skin — a defect specific to TimezonePicker
// rendering its search input inline in the host's own DOM. TimezonePicker was
// deleted in favor of the shared `Select` primitive (primitives/Select.tsx),
// whose search input (when `searchable`) renders inside `AnchoredPopover`'s
// `FloatingPortal`, never nested inside a host container at all — so that
// class of host-cascade collision has no surface left to occur on.

const VIEWPORT = { height: 900, width: 1440 } as const;

// ── Notice tray ───────────────────────────────────────────────────────────────

// The tray as NoticeOverlay renders it. `NoticeOverlay.test.tsx` is what keeps
// this in step: it asserts the tray/notice/bubble nesting and class names that
// the opacity claim below is stated against.
const NOTICE_TONES = ["info", "error"] as const;

const NOTICE_FIXTURE = `
  ${renderToStaticMarkup(createElement(Stack, { gap: "normal", className: "perdura-notice-tray", "aria-live": "polite", role: "status", dangerouslySetInnerHTML: { __html: `
    <div class="perdura-notice is-info">
      <div class="perdura-notice__bubble">
        ${renderToStaticMarkup(createElement(Row, { align: "start", gap: "normal", className: "perdura-notice__body", dangerouslySetInnerHTML: { __html: `
          <span class="perdura-notice-message">Settings saved.</span>
          <button class="btn btn--row perdura-notice-dismiss" type="button">
            <svg aria-hidden="true" height="13" width="13"></svg>
          </button>
        ` } }))}
      </div>
    </div>
  ` } }))}
`;

// Same tray, error tone, so both tones are asked the same question.
const NOTICE_FIXTURE_ERROR = NOTICE_FIXTURE.replace("perdura-notice is-info", "perdura-notice is-error")
  .replace("Settings saved.", "Build failed.");

/**
 * Read the resolved background of one bubble. Opacity is a paint contract, so
 * the test reads the browser's resolved alpha instead of a declaration that
 * could merely name a background.
 */
async function readBubbleSurface(
  renderPage: ReturnType<typeof useStyledPage>,
  tone: (typeof NOTICE_TONES)[number],
): Promise<{ backgroundColor: string; backgroundIsOpaque: boolean }> {
  const page = await renderPage({
    markup: tone === "error" ? NOTICE_FIXTURE_ERROR : NOTICE_FIXTURE,
    viewport: VIEWPORT,
  });
  const selector = `.perdura-notice.is-${tone} .perdura-notice__bubble`;
  return page.evaluate((bubbleSelector: string) => {
    const bubble = document.querySelector(bubbleSelector);
    if (bubble === null) {
      throw new Error(`notice fixture is incomplete: no ${bubbleSelector}`);
    }
    const style = getComputedStyle(bubble);
    const color = style.backgroundColor.trim();
    const rgbaMatch = color.match(/^rgba?\(([^)]+)\)$/u);
    if (rgbaMatch !== null) {
      const channels = rgbaMatch[1]?.split(/[,/\s]+/u).filter(Boolean) ?? [];
      const alpha = channels.length < 4 ? 1 : Number(channels[3]);
      return { backgroundColor: color, backgroundIsOpaque: alpha === 1 };
    }
    return {
      backgroundColor: color,
      backgroundIsOpaque: !color.includes("/") && color !== "transparent",
    };
  }, selector);
}

describe("surface skin authority", () => {
  const renderPage = useStyledPage();

  it.each(NOTICE_TONES)("resolves the %s notice to an opaque surface", async (tone) => {
    const surface = await readBubbleSurface(renderPage, tone);

    expect(surface.backgroundColor).not.toBe("transparent");
    expect(surface.backgroundIsOpaque).toBe(true);
  });
});
