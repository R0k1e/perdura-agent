// @vitest-environment node
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Select } from "@/primitives/Select";
import { TextField } from "@/primitives/TextField";
import { useStyledPage } from "./testUtils";

const ignore = () => undefined;
const FIELDS = renderToStaticMarkup(createElement("div", { style: { overflow: "hidden", width: 320 } },
  createElement(TextField, { id: "input", ariaLabel: "Input", value: "", onChange: ignore }),
  createElement(TextField, { id: "textarea", ariaLabel: "Text", multiline: true, value: "", onChange: ignore }),
  createElement(TextField, { id: "errored", ariaLabel: "Errored", errorMessage: "Invalid", value: "", onChange: ignore }),
  createElement("div", { id: "select-field", style: { display: "contents" } },
    createElement(Select<string>, { ariaLabel: "Choice", emptyOptionsMessage: "None", placeholder: "Pick", options: [{ value: "only", label: "Only" }], value: "only", onChange: ignore })),
));

describe("field focus ring", () => {
  const renderPage = useStyledPage();

  it.each([
    ["input", "#input"],
    ["textarea", "#textarea"],
    ["select", "#select-field .select__control"],
    ["errored", "#errored"],
  ])("draws the %s ring inside its own box, where no container can clip it", async (_field, selector) => {
    const page = await renderPage({ markup: FIELDS, viewport: { width: 640, height: 480 } });
    await page.locator(selector).focus();
    const ring = await page.locator(selector).evaluate((element) => {
      const style = getComputedStyle(element);
      return { style: style.outlineStyle, width: parseFloat(style.outlineWidth), offset: parseFloat(style.outlineOffset) };
    });
    expect(ring.style).toBe("solid");
    expect(ring.width).toBeGreaterThan(0);
    expect(ring.width + ring.offset).toBeLessThanOrEqual(0);
  });

  it("keeps the error tone on the ring of a focused errored field", async () => {
    const page = await renderPage({ markup: FIELDS, viewport: { width: 640, height: 480 } });
    const outlineColor = (id: string) => page.locator(`#${id}`).evaluate(element => getComputedStyle(element).outlineColor);
    await page.locator("#input").focus();
    const ordinary = await outlineColor("input");
    await page.locator("#errored").focus();
    expect(await outlineColor("errored")).not.toBe(ordinary);
  });
});
