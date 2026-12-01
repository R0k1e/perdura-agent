// @vitest-environment node

import { Row } from "@/primitives/StyleUtilities";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Button, type ButtonVariant } from "@/primitives/Button";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { RadioControl } from "@/primitives/RadioControl";
import { useStyledPage } from "@/styles/testUtils";

// Variant and size are independent public props. Measure the real component
// across both axes so compact actions stay smaller while preserving the
// approved readable text roles and the geometry of fixed variants.

/**
 * Variants whose box is the shared button box, so `size` selects within it.
 * `Button` types this set; it is restated here as the suite's own enumeration
 * so a variant added to one axis without the other shows up as a diff.
 */
const SIZED_VARIANTS = ["default", "chip", "danger", "ghost", "link", "primary", "secondary", "tab"] as const;

/** Variants that own their whole box, and so have no size axis to select in. */
const FIXED_VARIANTS: readonly ButtonVariant[] = ["icon", "icon-danger", "option", "row", "tree"];

const VIEWPORT = { height: 900, width: 1200 } as const;

// `display: block` on the row wrappers so each case owns a line and reports its
// own height; the buttons themselves keep whatever display their own rules give
// them.
const HARNESS = `
  html, body { margin: 0; }
  [data-case] { display: block; }
`;

function caseMarkup(name: string, props: Record<string, unknown>): string {
  return `<div data-case="${name}">${renderToStaticMarkup(
    createElement(Button, { ...props, children: "Label" }),
  )}</div>`;
}

const FIXTURE = [
  ...SIZED_VARIANTS.flatMap((variant) => [
    caseMarkup(`${variant}/default`, { variant }),
    caseMarkup(`${variant}/sm`, { size: "sm", variant }),
  ]),
  ...FIXED_VARIANTS.map((variant) => caseMarkup(`${variant}/default`, { variant })),
].join("");

describe("button size axis", () => {
  const renderPage = useStyledPage();

  type ControlBox = Readonly<{ fontSize: number; height: number; minHeight: number }>;

  async function boxes(): Promise<Readonly<Record<string, ControlBox>>> {
    const page = await renderPage({ harnessStyles: HARNESS, markup: FIXTURE, viewport: VIEWPORT });
    return page.evaluate(() => {
      const measured: Record<string, ControlBox> = {};
      for (const holder of document.querySelectorAll<HTMLElement>("[data-case]")) {
        const control = holder.firstElementChild;
        if (control === null) {
          throw new Error(`button size fixture is incomplete: ${holder.dataset.case} rendered nothing`);
        }
        const style = getComputedStyle(control);
        measured[holder.dataset.case ?? ""] = {
          fontSize: parseFloat(style.fontSize),
          height: control.getBoundingClientRect().height,
          minHeight: parseFloat(style.minHeight) || 0,
        };
      }
      return measured;
    });
  }

  async function heights(): Promise<Readonly<Record<string, number>>> {
    const measured = await boxes();
    return Object.fromEntries(Object.entries(measured).map(([name, box]) => [name, box.height]));
  }

  it("gives every sized variant a smaller box at size=\"sm\" than at its default", async () => {
    const measured = await heights();

    const inert = SIZED_VARIANTS.filter(
      (variant) => measured[`${variant}/sm`] >= measured[`${variant}/default`],
    );
    expect(inert).toEqual([]);
  });

  it("holds every variant's declared box with readable control typography", async () => {
    const measured = await boxes();
    const cases = Object.entries(measured);

    // Size owns the ordinary floor. Tab, icon, option, row and tree keep the
    // boxes their own rules declare. A row still follows its content.
    expect(Object.fromEntries(cases.map(([name, box]) => [name, box.minHeight]))).toEqual({
      "default/default": 40,
      "default/sm": 28,
      "chip/default": 40,
      "chip/sm": 28,
      "danger/default": 40,
      "danger/sm": 28,
      "ghost/default": 40,
      "ghost/sm": 28,
      "link/default": 40,
      "link/sm": 28,
      "primary/default": 40,
      "primary/sm": 28,
      "secondary/default": 40,
      "secondary/sm": 28,
      "tab/default": 34,
      "tab/sm": 28,
      "icon/default": 0,
      "icon-danger/default": 0,
      "option/default": 34,
      "row/default": 0,
      "tree/default": 26,
    });
    expect(cases.filter(([, box]) => box.height < box.minHeight).map(([name]) => name)).toEqual([]);
    // The chrome square owns its height outright, independent of its label.
    expect([measured["icon/default"].height, measured["icon-danger/default"].height]).toEqual([28, 28]);

    // Controls read at control type at their default size; the compact tab
    // may step down to meta type and nothing goes below it.
    expect(
      cases.filter(([name, box]) => name.endsWith("/default") && box.fontSize < 15).map(([name]) => name),
    ).toEqual([]);
    expect(cases.filter(([, box]) => box.fontSize < 13).map(([name]) => name)).toEqual([]);
  });

  it.each([
    { width: 1440, parent: 180 },
    { width: 430, parent: 160 },
  ])("matches primary and secondary geometry for a wrapping label at $width", async ({ width, parent }) => {
    const label = "Approve this unusually long pending device name that must wrap onto several lines";
    const cases = ["default", "sm"] as const;
    const markup = renderToStaticMarkup(createElement("div", null, cases.map(size => createElement("div", { key: size, "data-size": size, style: { width: parent } },
      (["primary", "secondary"] as const).flatMap(variant => (["enabled", "disabled"] as const).map(state =>
        createElement(Button, { key: `${variant}-${state}`, variant, size, disabled: state === "disabled", children: label }),
      )),
    ))));
    const page = await renderPage({ markup, viewport: { width, height: 900 } });
    const measured = await page.evaluate(() => {
      function box(control: Element) {
        const style = getComputedStyle(control);
        const bounds = control.getBoundingClientRect();
        return {
          height: bounds.height,
          fontSize: style.fontSize,
          lineHeight: style.lineHeight,
          padding: `${style.paddingTop} ${style.paddingRight} ${style.paddingBottom} ${style.paddingLeft}`,
          alignItems: style.alignItems,
          borderTop: style.borderTopWidth,
          borderBottom: style.borderBottomWidth,
        };
      }
      return [...document.querySelectorAll<HTMLElement>("[data-size]")].map(group => {
        const buttons = [...group.querySelectorAll("button")];
        const primary = buttons.filter((_, index) => index < 2).map(box);
        const secondary = buttons.filter((_, index) => index >= 2).map(box);
        return { primary, secondary, wrapped: buttons.every(button => button.getBoundingClientRect().height > 40 || group.dataset.size === "sm") };
      });
    });
    for (const size of measured) {
      expect(size.primary).toEqual(size.secondary);
      expect(size.primary[0]).toEqual(size.primary[1]);
      expect(size.primary[0]?.borderTop).toBe("1px");
      expect(size.primary[0]?.height).toBeGreaterThan(size.primary[0]?.fontSize === undefined ? 0 : 28);
    }
    expect(measured[0]?.primary[0]?.height).toBeGreaterThan(40);
    expect(measured[1]?.primary[0]?.height).toBeGreaterThan(28);
  });

  it("keeps the touch hit layer and keyboard focus without inflating the visible box", async () => {
    const markup = renderToStaticMarkup(createElement("div", null,
      createElement(Button, { variant: "primary", children: "Allow" }),
      createElement(Button, { variant: "secondary", children: "Deny" }),
      createElement(Button, { variant: "icon", "aria-label": "Close", children: "×" }),
    ));
    const wide = await renderPage({ markup, hasTouch: false, viewport: { width: 1440, height: 900 } });
    const designed = await wide.locator("button").evaluateAll(buttons => buttons.map(button => button.getBoundingClientRect().height));
    const touch = await renderPage({ markup, hasTouch: true, viewport: { width: 430, height: 900 } });
    const reached = await touch.locator("button").evaluateAll(buttons => buttons.map(button => {
      const after = getComputedStyle(button, "::after");
      return {
        height: button.getBoundingClientRect().height,
        hit: Math.min(parseFloat(after.minWidth), parseFloat(after.minHeight)),
      };
    }));
    expect(reached.map(box => box.height)).toEqual(designed);
    expect(reached.map(box => box.hit)).toEqual([44, 44, 44]);
    await touch.locator("button").first().focus();
    const focus = await touch.locator("button").first().evaluate(button => {
      const style = getComputedStyle(button);
      return { matches: button.matches(":focus-visible"), outline: style.outlineStyle, width: style.outlineWidth };
    });
    expect(focus.matches).toBe(true);
    expect(focus.outline).not.toBe("none");
    expect(parseFloat(focus.width)).toBeGreaterThan(0);
  });
});

describe("effective task actions", () => {
  const renderPage = useStyledPage();
  it("holds a confirmation in a wide conversation to the one card width", async () => {
    const markup = renderToStaticMarkup(createElement("div", { className: "personal-agent-window", style: { width: 1100 } },
      createElement("div", { className: "chat-bubble-row chat-bubble-row--agent" },
        createElement("div", { className: "chat-bubble chat-bubble--interaction" }, "Confirm"),
        createElement("div", { className: "chat-bubble" }, "x".repeat(4000)))));
    const page = await renderPage({ markup, hasTouch: false, viewport: { width: 1200, height: 800 } });
    const card = await page.locator(".chat-bubble--interaction").evaluate(element => [element.getBoundingClientRect().width, getComputedStyle(document.documentElement).getPropertyValue("--confirm-card-width").trim()]);
    expect(card).toEqual([parseFloat(String(card[1])), card[1]]);
  });

  it.each([false, true])("keeps new applications reachable with touch=%s", async (hasTouch) => {
    const button = (label: string) => createElement(Button, { size: "sm", variant: "primary", children: label });
    const markup = renderToStaticMarkup(createElement("div", null,
      createElement("div", { className: "personal-inline-decision" }, createElement(Row, { align: "center", gap: "normal", className: "personal-inline-metadata-actions" },
        createElement(Row<"label">, { as: "label", align: "center", gap: "normal", className: "personal-inline-metadata" }, createElement(RadioControl, { checked: false, onChange: () => undefined, wrapperClassName: "agent-form-option-control" }), "Lowest cost"))),
      createElement("div", { className: "personal-application-document" },
        createElement("div", { className: "personal-application-bar" }, button("New application")),
        createElement(SurfaceEmptyState, { icon: null, title: "No applications", action: button("Create first application") })),
    ));
    const page = await renderPage({ markup, hasTouch, viewport: { width: 390, height: 844 } });
    const boxes = await page.locator("button:not(.btn--icon)").evaluateAll(buttons => buttons.map(button => ({ height: button.getBoundingClientRect().height, font: parseFloat(getComputedStyle(button).fontSize) })));
    expect(boxes).toHaveLength(2);
    for (const box of boxes) {
      expect(box.height).toBeGreaterThanOrEqual(hasTouch ? 44 : 40);
      expect(box.font).toBeGreaterThanOrEqual(15);
    }
    const choice = page.locator(".personal-inline-metadata-actions > label");
    const bounds = await choice.boundingBox();
    if (bounds === null) throw new Error("Missing choice target");
    expect(bounds.height).toBeGreaterThanOrEqual(hasTouch ? 44 : 40);
    await choice.click({ position: { x: bounds.width - 2, y: bounds.height - 2 } });
    expect(await choice.locator('input[type="radio"]').isChecked()).toBe(true);
  });
});
