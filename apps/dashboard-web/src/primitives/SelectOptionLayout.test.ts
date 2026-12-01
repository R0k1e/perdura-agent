import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Button } from "@/primitives/Button";
import { useStyledPage } from "@/styles/testUtils";

// A Select option (`Select.tsx`: `<Button variant="option" className="select-option" ...>`,
// rendering `class="btn btn--option select-option"`) is measured against the
// same base `.btn` reset every other button variant resolves against
// (`primitives.css`), so its own `border-radius: var(--radius-sm)` only wins
// on cascade order rather than a stronger selector — worth a real computed-
// style check rather than trusting the file's declaration order to hold.
const option = (selected: boolean, label: string) => renderToStaticMarkup(
  createElement(Button, { variant: "option", className: "select-option", "aria-selected": selected, role: "option" }, createElement("span", { className: "select-option__label" }, label)),
);
const SELECT_OPTION_MARKUP = `<div class="fixture">${option(false, "First")}${option(true, "Second")}</div>`;

const HARNESS_STYLES = `
  * { box-sizing: border-box; }
  body { margin: 0; }
  .fixture { display: flex; flex-direction: column; gap: 4px; inline-size: 320px; }
`;

const VIEWPORT = { height: 240, width: 360 } as const;

describe("Select option corners", () => {
  const renderStyledPage = useStyledPage();

  it("renders rounded, not square, whether or not the option is selected", async () => {
    const page = await renderStyledPage({
      harnessStyles: HARNESS_STYLES,
      markup: SELECT_OPTION_MARKUP,
      viewport: VIEWPORT,
    });
    const measured = await page.evaluate(() => {
      const options = [...document.querySelectorAll<HTMLElement>(".select-option")];
      return options.map((option) => ({
        selected: option.getAttribute("aria-selected"),
        borderRadius: getComputedStyle(option).borderRadius,
      }));
    });

    expect(measured).toHaveLength(2);
    for (const { borderRadius } of measured) {
      expect(borderRadius).not.toBe("0px");
    }
  });
});
