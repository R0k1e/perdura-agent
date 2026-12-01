// @vitest-environment jsdom

import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { SplitSurface, SplitSurfacePane } from "./SplitSurface";

describe("SplitSurface", () => {
  it("owns the labelled rail and detail pane composition", () => {
    const markup = renderToStaticMarkup(
      <SplitSurface compactMode="master-detail" detailOpen>
        <SplitSurfacePane kind="rail" label="Events">
          rail
        </SplitSurfacePane>
        <SplitSurfacePane kind="detail" label="Event detail">
          detail
        </SplitSurfacePane>
      </SplitSurface>,
    );

    const template = document.createElement("template");
    template.innerHTML = markup;
    expect([...template.content.querySelectorAll("section")].map(pane => pane.getAttribute("aria-label"))).toEqual([
      "Events",
      "Event detail",
    ]);
    expect(template.content.firstElementChild?.getAttribute("data-detail-open")).toBe("true");
  });
});
