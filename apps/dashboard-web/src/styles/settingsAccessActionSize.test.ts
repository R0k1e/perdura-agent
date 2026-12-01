// @vitest-environment node

import { renderToStaticMarkup } from "react-dom/server";
import { createElement } from "react";
import { Row } from "@/primitives/StyleUtilities";
import { describe, expect, it } from "vitest";
import { useStyledPage, type StyledPageViewport } from "@/styles/testUtils";

const WIDE_VIEWPORT = { height: 800, width: 1200 } as const;
const COMPACT_VIEWPORT = { height: 800, width: 820 } as const;

const ACCESS_ACTION_MARKUP = `
  ${renderToStaticMarkup(createElement(Row, { align: "center", gap: "loose", className: "connection-row-controls", dangerouslySetInnerHTML: { __html: `
    <button class="btn btn--secondary settings-access-action" type="button">
      Re-check
    </button>
    <button class="btn btn--primary settings-access-action" type="button">
      <span aria-hidden="true">✓</span>
      Set up remote access
    </button>
  ` } }))}
  <button class="btn btn--secondary settings-unrelated-action" type="button">
    Unrelated secondary action
  </button>
`;

type ButtonGeometry = Readonly<{
  heights: readonly [number, number];
  unrelatedHeight: number;
  widths: readonly [number, number];
}>;

describe("settings access action button sizing", () => {
  const renderPage = useStyledPage();

  async function readGeometry(
    viewport: StyledPageViewport,
  ): Promise<ButtonGeometry> {
    const page = await renderPage({
      markup: ACCESS_ACTION_MARKUP,
      viewport,
    });
    return page.evaluate(() => {
      const buttons = Array.from(
        document.querySelectorAll<HTMLButtonElement>(
          ".connection-row-controls > .settings-access-action",
        ),
      );
      if (buttons.length !== 2) {
        throw new Error(
          `settings access fixture is incomplete: expected 2 buttons, got ${buttons.length}`,
        );
      }
      const [recheck, setup] = buttons;
      if (recheck === undefined || setup === undefined) {
        throw new Error("settings access fixture did not provide both buttons");
      }
      const recheckBox = recheck.getBoundingClientRect();
      const setupBox = setup.getBoundingClientRect();
      const unrelated = document.querySelector<HTMLButtonElement>(
        ".settings-unrelated-action",
      );
      if (unrelated === null) {
        throw new Error("settings access fixture did not provide unrelated action");
      }
      return {
        heights: [recheckBox.height, setupBox.height],
        unrelatedHeight: unrelated.getBoundingClientRect().height,
        widths: [recheckBox.width, setupBox.width],
      };
    });
  }

  it("gives both wide-layout access actions the default button height", async () => {
    const geometry = await readGeometry(WIDE_VIEWPORT);

    expect(geometry.heights).toEqual([40, 40]);
    expect(geometry.unrelatedHeight).toBe(40);
    expect(geometry.widths[0]).not.toBe(geometry.widths[1]);
  });

  it("keeps both access actions the same height in compact layout", async () => {
    const geometry = await readGeometry(COMPACT_VIEWPORT);

    expect(geometry.heights).toEqual([40, 40]);
  });
});
