// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { PermissionPresetChoices } from "@/domains/settings/PermissionsSettings";
import { FieldControl } from "@/domains/settings/settingsControls";
import { Button } from "@/primitives/Button";
import { SettingField, SettingsGroup, SettingsSectionFrame } from "@/primitives/settingsDisplay";
import { ProductPage } from "@/shell/ProductPage";
import { useStyledPage } from "@/styles/testUtils";

// Four English presets are one nowrap track. At a 390px viewport the content
// inset is the page gutter, and the track used to paint across that gutter to
// the viewport edge. The network label sits in the settings row, beside the
// switch, not inside the track.

const PAGE = renderToStaticMarkup(
  createElement(
    ProductPage,
    null,
    createElement(
      "div",
      { className: "settings-shell" },
      createElement(
        "div",
        { className: "settings-layout" },
        createElement(
          "nav",
          { className: "settings-rail" },
          createElement(
            Button,
            {
              "aria-selected": true,
              className: "settings-nav-item is-active",
              role: "tab",
              variant: "row",
            },
            createElement(
              "div",
              { className: "settings-nav-copy" },
              createElement("strong", null, "Permissions"),
            ),
          ),
        ),
        createElement(
          "section",
          { className: "settings-panel" },
          createElement(
            "header",
            { className: "settings-page-heading" },
            createElement("h1", null, "Permissions"),
          ),
          createElement(
            "section",
            { role: "tabpanel" },
            createElement(
              SettingsSectionFrame,
              null,
              createElement(SettingsGroup, {
                title: "Permissions",
                children: createElement(PermissionPresetChoices, {
                  approval: "on-request",
                  disabled: false,
                  onSelect: () => undefined,
                  sandbox: "workspace-write",
                }),
              }),
              createElement(SettingsGroup, {
                title: "Advanced",
                children: createElement(SettingField, {
                  description:
                    "On by default. Off makes network a leaving that follows the approval policy.",
                  label: "Network",
                  children: createElement(FieldControl, {
                    editable: true,
                    kind: "boolean",
                    label: "Network",
                    onChange: () => undefined,
                    value: true,
                  }),
                }),
              }),
            ),
          ),
        ),
      ),
    ),
  ),
);

describe("Permission presets stay inside the compact content inset", () => {
  const renderPage = useStyledPage();

  it("wraps or scrolls the four presets inside the content region at 390px", async () => {
    const page = await renderPage({ markup: PAGE, viewport: { height: 844, width: 390 } });
    const geometry = await page.evaluate(() => {
      const required = (selector: string): HTMLElement => {
        const element = document.querySelector<HTMLElement>(selector);
        if (element === null) throw new Error(`missing ${selector}`);
        return element;
      };
      const canvas = required(".product-page-canvas");
      const pageEl = required(".product-page");
      const strip = required(".permission-presets > .settings-segments");
      const label = required(".setting-row-label");
      const toggle = required(".settings-switch");
      const canvasStyle = getComputedStyle(canvas);
      const canvasRect = canvas.getBoundingClientRect();
      const stripRect = strip.getBoundingClientRect();
      const labelRect = label.getBoundingClientRect();
      const toggleRect = toggle.getBoundingClientRect();
      const contentLeft = canvasRect.left + parseFloat(canvasStyle.paddingLeft);
      const contentRight = canvasRect.right - parseFloat(canvasStyle.paddingRight);
      const buttons = [...strip.querySelectorAll<HTMLElement>('[role="radio"]')].map((button) => {
        const rect = button.getBoundingClientRect();
        return { left: rect.left, right: rect.right };
      });
      return {
        buttons,
        canvasOverflow: canvas.scrollWidth - canvas.clientWidth,
        contentLeft,
        contentRight,
        docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        overflowX: getComputedStyle(strip).overflowX,
        pageOverflow: pageEl.scrollWidth - pageEl.clientWidth,
        radioCount: buttons.length,
        stripLeft: stripRect.left,
        stripOverflow: strip.scrollWidth - strip.clientWidth,
        stripRight: stripRect.right,
        switchLeft: toggleRect.left,
        switchText: toggle.querySelector("span")?.textContent ?? null,
        labelRight: labelRect.right,
      };
    });
    expect(geometry.radioCount).toBe(4);
    expect(geometry.pageOverflow).toBeLessThanOrEqual(1);
    expect(geometry.canvasOverflow).toBeLessThanOrEqual(1);
    expect(geometry.docOverflow).toBeLessThanOrEqual(1);
    expect(geometry.stripLeft).toBeGreaterThanOrEqual(geometry.contentLeft - 0.5);
    expect(geometry.stripRight).toBeLessThanOrEqual(geometry.contentRight + 0.5);
    const wrapped = geometry.stripOverflow <= 1 && geometry.buttons.every((button) => button.left >= geometry.stripLeft - 0.5 && button.right <= geometry.stripRight + 0.5);
    const scrolling = geometry.overflowX === "auto" && geometry.stripOverflow > 1;
    expect(wrapped || scrolling).toBe(true);
    expect(geometry.switchLeft).toBeGreaterThanOrEqual(geometry.labelRight - 0.5);
    expect(geometry.switchText).toBe("");
  });
});
