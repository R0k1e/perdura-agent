// @vitest-environment node
import { Grid } from "@/primitives/StyleUtilities";

import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { describe, expect, it } from "vitest";
import { AttentionList } from "@/domains/observability/AttentionPanel";
import { FieldControl } from "@/domains/settings/settingsControls";
import { SettingsRow, SettingField } from "@/primitives/settingsDisplay";
import { useStyledPage } from "@/styles/testUtils";

// Settings renders both as the full centre-view page and inside the shared
// DetailLayer overlay (`data-size="large"`, a fixed 47.5rem/760px shell minus
// its own `--page-surface-inset` padding — 728px of usable `.settings-shell`
// container width, per detail-layer-body's padding in primitives.css). At
// that width the rail (248px) plus a `.setting-row`'s label column
// (minmax(220px,268px)) leaves too little for a Select value, which used to
// truncate hard instead of the row stacking the way it already does at the
// narrower 480px full-mobile tier.

function settingsPanel(...rows: ReactNode[]) {
  return createElement(SplitSurfacePane, { as: "section", className: "settings-panel", kind: "detail" }, ...rows);
}

const FIXTURE = renderToStaticMarkup(createElement("div", { className: "settings-shell" },
  createElement(SplitSurface, { className: "settings-layout", ...{ "data-phone-view": "detail" } },
    createElement(SplitSurfacePane, { as: "aside", className: "settings-rail", kind: "rail", label: "Settings sections" }),
    settingsPanel(createElement(SettingsRow, {
      label: "User timezone",
      children: createElement(FieldControl, { kind: "timezone", editable: true, value: "Asia/Shanghai", onChange: () => undefined }),
    })),
  ),
));

describe("Settings row stacking at the DetailLayer overlay width", () => {
  const renderPage = useStyledPage();

  async function rowGeometry(shellWidthPx: number) {
    const page = await renderPage({
      harnessStyles: `.settings-shell { inline-size: ${shellWidthPx}px; }`,
      markup: FIXTURE,
      viewport: { height: 800, width: 1200 },
    });
    return page.evaluate(() => {
      const required = (selector: string): HTMLElement => {
        const element = document.querySelector<HTMLElement>(selector);
        if (element === null) {
          throw new Error(`Settings row fixture is missing ${selector}`);
        }
        return element;
      };
      const label = required(".setting-row-label");
      const control = required(".setting-control");
      const value = required(".select-trigger__value");
      return {
        controlTop: control.getBoundingClientRect().top,
        controlWidth: control.getBoundingClientRect().width,
        labelBottom: label.getBoundingClientRect().bottom,
        valueWidth: value.getBoundingClientRect().width,
      };
    });
  }

  it("stacks the label above the control at the DetailLayer overlay's ~728px width", async () => {
    const geometry = await rowGeometry(728);
    // Stacked: the control's own row starts at or after the label's bottom
    // edge, and the control is free to take the row's whole inline size
    // rather than sharing it with a 220-268px label column.
    expect(geometry.controlTop).toBeGreaterThanOrEqual(geometry.labelBottom);
  });

  it("keeps the label and control side by side on the full-page width", async () => {
    const geometry = await rowGeometry(1000);
    expect(geometry.controlTop).toBeLessThan(geometry.labelBottom);
  });
});

// Compact numeric explanations use the full row above their control; boolean
// switches stay beside their label. Wide rows retain side-by-side controls.
describe("Settings field rows", () => {
  const renderPage = useStyledPage();
  const field = (kind: "number" | "boolean" | "timezone", editable = true) => createElement(SettingField, { label: "Retained diagnostics", description: "Older traces are deleted once more than this many are kept; leave it empty for the default.", children: createElement(FieldControl, { kind, editable, value: null, onChange: () => undefined }) });

  it.each([360, 728, 1000])("keeps explanations readable with reachable controls in a %spx settings shell", async (shellWidthPx) => {
    const page = await renderPage({
      harnessStyles: `.settings-shell { inline-size: ${shellWidthPx}px; }`,
      markup: `${renderToStaticMarkup(createElement(Grid, { columns: "single", className: "settings-shell", dangerouslySetInnerHTML: { __html: `${renderToStaticMarkup(settingsPanel(field("number"), field("boolean")))}` } }))}`,
      viewport: { height: 800, width: 1200 },
    });
    const rows = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>(".setting-row--field")].map((row) => {
      const label = row.querySelector<HTMLElement>(".setting-row-label")!.getBoundingClientRect();
      const control = row.querySelector<HTMLElement>(".setting-control > *")!.getBoundingClientRect();
      return { beside: control.left >= label.right - 0.5 && control.top < label.bottom, controlTop: control.top, labelBottom: label.bottom, labelWidth: label.width, rowWidth: row.clientWidth, controlWidth: control.width, rowRight: row.getBoundingClientRect().right, controlRight: control.right, overflow: row.scrollWidth - row.clientWidth };
    }));
    for (const [index, row] of rows.entries()) {
      if (shellWidthPx <= 480 && index === 0) {
        expect(row.controlTop).toBeGreaterThanOrEqual(row.labelBottom);
        expect(row.labelWidth).toBeGreaterThanOrEqual(row.rowWidth - 1);
      } else {
        expect(row.beside).toBe(true);
        expect(Math.abs(row.rowRight - row.controlRight)).toBeLessThanOrEqual(1);
      }
      expect(row.overflow).toBeLessThanOrEqual(1);
    }
    expect(rows[0]?.controlWidth).toBeLessThanOrEqual(160);
  });
  it.each([360, 728, 1000])("sizes browser preferences and scoped selection controls consistently at %spx", async (width) => {
    const control = () => createElement(FieldControl, { kind: "timezone", editable: true, value: null, onChange: () => undefined });
    const rows = renderToStaticMarkup(createElement(SettingsRow, { label: "Display language", children: control() })) + renderToStaticMarkup(createElement(SettingField, { label: "User timezone", children: control() }));
    const page = await renderPage({ markup: `${renderToStaticMarkup(createElement(Grid, { columns: "single", className: "settings-shell", dangerouslySetInnerHTML: { __html: `${rows}` } }))}`, harnessStyles: `.settings-shell { width: ${width}px; }`, viewport: { width: 1200, height: 800 } });
    const widths = await page.locator(".select-trigger").evaluateAll((controls) => controls.map((control) => ({ width: control.getBoundingClientRect().width, right: control.getBoundingClientRect().right })));
    expect(widths).toHaveLength(2);
    expect(widths[0]?.width).toBeCloseTo(widths[1]!.width, 0);
    expect(widths[0]?.right).toBeCloseTo(widths[1]!.right, 0);
    expect(widths[0]?.width).toBeCloseTo(width <= 820 ? width : 320, 0);
  });

  it("keeps a compact read-only policy explanation above its value", async () => {
    const page = await renderPage({ markup: `${renderToStaticMarkup(createElement(Grid, { columns: "single", className: "settings-shell", dangerouslySetInnerHTML: { __html: `${renderToStaticMarkup(field("number", false))}` } }))}`, harnessStyles: `.settings-shell { width: 360px; }`, viewport: { width: 1200, height: 800 } });
    const geometry = await page.evaluate(() => {
      const row = document.querySelector<HTMLElement>(".setting-row--field")!;
      const label = row.querySelector<HTMLElement>(".setting-row-label")!.getBoundingClientRect();
      const value = row.querySelector<HTMLElement>(".field--readonly")!.getBoundingClientRect();
      return { labelBottom: label.bottom, valueTop: value.top, valueWidth: value.width, width: row.clientWidth, overflow: row.scrollWidth - row.clientWidth };
    });
    expect(geometry.valueTop).toBeGreaterThanOrEqual(geometry.labelBottom);
    expect(geometry.valueWidth).toBeCloseTo(geometry.width, 0);
    expect(geometry.overflow).toBeLessThanOrEqual(1);
  });

  it("gives a selection control the available compact width without horizontal overflow", async () => {
    const page = await renderPage({
      harnessStyles: `.settings-shell { inline-size: 360px; }`,
      markup: `${renderToStaticMarkup(createElement(Grid, { columns: "single", className: "settings-shell", dangerouslySetInnerHTML: { __html: `${renderToStaticMarkup(settingsPanel(field("timezone")))}` } }))}`,
      viewport: { height: 800, width: 1200 },
    });
    const geometry = await page.evaluate(() => {
      const row = document.querySelector<HTMLElement>(".setting-row--field")!;
      const label = row.querySelector<HTMLElement>(".setting-row-label")!.getBoundingClientRect();
      const control = row.querySelector<HTMLElement>(".select-trigger")!.getBoundingClientRect();
      return { labelBottom: label.bottom, controlTop: control.top, controlWidth: control.width, rowWidth: row.clientWidth, overflow: row.scrollWidth - row.clientWidth };
    });
    expect(geometry.controlTop).toBeGreaterThanOrEqual(geometry.labelBottom);
    expect(geometry.controlWidth).toBeCloseTo(geometry.rowWidth, 0);
    expect(geometry.overflow).toBe(0);
  });

});

describe("Settings diagnostic attention rows", () => {
  const renderPage = useStyledPage();
  it.each([350, 800])("keeps diagnostic text and timestamps separate at %spx", async (width) => {
    const markup = renderToStaticMarkup(createElement(AttentionList, {
      groups: [{ context_id: null, inference_id: null, kind: "diagnostic", severity: "error", subject: "context.owner_failed", summary: "Context owner failed during command (MessageLogOperationFailed)", superseded: false, occurrence_count: 3, first_occurred_at: 1770000000, last_occurred_at: 1770000010, latest_code_run_number: null }],
      runLabels: new Map(), onSelect: () => undefined,
    }));
    const page = await renderPage({ markup, harnessStyles: `.attention-list { width: ${width}px; }`, viewport: { width: 1200, height: 800 } });
    const geometry = await page.evaluate(() => {
      const main = document.querySelector<HTMLElement>(".attention-main")!.getBoundingClientRect();
      const time = document.querySelector<HTMLElement>(".attention-when")!.getBoundingClientRect();
      const row = document.querySelector<HTMLElement>(".attention-row")!;
      return { mainBottom: main.bottom, mainRight: main.right, timeTop: time.top, timeLeft: time.left, overflow: row.scrollWidth - row.clientWidth };
    });
    if (width <= 520) expect(geometry.timeTop).toBeGreaterThanOrEqual(geometry.mainBottom);
    else expect(geometry.timeLeft).toBeGreaterThanOrEqual(geometry.mainRight);
    expect(geometry.overflow).toBeLessThanOrEqual(1);
  });
});
