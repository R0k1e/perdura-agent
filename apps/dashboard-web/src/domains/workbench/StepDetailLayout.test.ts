// @vitest-environment node

import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { describe, expect, it } from "vitest";
import type { DashboardRunStepView, DashboardStepFullContextViewOutput } from "@/generated/ui/schemas";
import { useStyledPage } from "@/styles/testUtils";
import { HandleDeltaDetail } from "./DataPlaneEntry";
import { StepDetailBody, type StepDetailPaneKey } from "./StepDetailBody";
import { StepDetailHead } from "./StepDetailDialog";
import { StepDetailPicker } from "./StepDetailPicker";
import type { StepListRow } from "./stepDetailModel";

const noop = () => undefined;
const unbroken = `value_${"recorded_".repeat(40)}`;
const step: DashboardRunStepView = {
  step_id: "s", context_id: "c", run_id: "r", step_seq: 7, status: "completed", agent_summary: unbroken, error: null,
  input_tokens: 18000, cached_input_tokens: 9000, output_tokens: 400, inference_ms: 3100, exec_ms: 400, admitted_at: 1, settled_at: 2,
  wake_trigger: { categories: [], inputs: [], entry_state: "continuation" }, work_item_transitions: [], tool_calls: [],
};
const message = {
  index: 0,
  display_at: "2026-02-02T10:40:00+08:00",
  message: {
    meta: { message_id: "m", name: "communication.message_posted", source: { kind: "runtime", component_id: "test", content_authority: "runtime" }, authority: "runtime", at: "2026-02-02T10:40:00+08:00", reply_to: null, caused_by: null },
    data: { text: "Are you there? This preview remains readable for two lines before the exact parts are opened." },
    guide: [],
    memory: [],
  },
};
const context = {
  availability: "available", model_id: "primary", operation_id: "op", parser_version: "2", memory_root: null, unavailable_reason: null,
  data_plane_sections: [], mailbox_items: [message],
  full_context: [{ role: "user", content: `https://example.test/${"unbroken".repeat(80)}?payload=${"x".repeat(400)}`, tool_calls: [], tool_call_id: null }],
  variables_diff: { items: [
    { public_path: "analysis", kind: "changed" as const, type_label: "dict", previous_excerpt: unbroken, current_excerpt: unbroken },
    { public_path: unbroken, kind: "added" as const, type_label: "str", current_excerpt: unbroken },
  ] },
} as unknown as DashboardStepFullContextViewOutput;
const detail = { status: "completed" as const, canonical_code: `print('${unbroken}')\n${"x = 1\n".repeat(90)}`, text_output: { text: unbroken, total_characters: unbroken.length, omitted_characters: 0 } };

// The whole dialog as production composes it; only the data is a fixture.
function dialogMarkup(pane: StepDetailPaneKey, recordedFileTouches: ReactNode = null) {
  return renderToStaticMarkup(createElement(AppDialog, {
    open: true, onClose: noop, title: unbroken, className: "step-dialog", bodyClassName: "step-dialog-body",
    headerContent: createElement(StepDetailHead, { title: unbroken, position: "148 / 148", pickerOpen: false, onTogglePicker: noop }),
  }, createElement(StepDetailBody, {
    connectionId: "remote", step, pane, onPaneChange: noop, recordedFileTouches, runName: "Run",
    detailQuery: { data: detail, isLoading: false },
    exactContextQuery: { data: context, isLoading: false },
    onOpenHandle: noop, onOpenVariable: noop,
  })));
}

describe("Step Run details", () => {
  const renderStyledPage = useStyledPage();
  const VIEWPORT = { width: 1440, height: 900 };

  it("never sets a record's label above the dialog's title", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("records"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      const read = (selector: string) => {
        const style = getComputedStyle(document.querySelector(selector)!);
        return { size: Number.parseFloat(style.fontSize), weight: Number.parseInt(style.fontWeight, 10) };
      };
      return { marker: read(".step-records .step-block-label"), title: read(".step-dialog-head h2") };
    });
    expect(measured.marker.size).toBeLessThan(measured.title.size);
    expect(measured.marker.weight).toBeLessThanOrEqual(measured.title.weight);
  });

  it("aligns an opened Message's closed row on its baseline grid", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("records"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      const head = document.querySelector<HTMLElement>(".step-message-head")!;
      const sender = document.querySelector<HTMLElement>(".step-message-from")!;
      const parts = document.querySelector<HTMLElement>(".step-message-parts")!;
      const preview = document.querySelector<HTMLElement>(".step-message-preview")!;
      const caret = head.querySelector<HTMLElement>(":scope > .perdura-disclosure-caret")!;
      const headBox = head.getBoundingClientRect();
      const senderBox = sender.getBoundingClientRect();
      return {
        alignItems: getComputedStyle(head).alignItems,
        caretDisplay: getComputedStyle(caret).display,
        inlineInset: senderBox.left - headBox.left,
        partsInset: headBox.right - parts.getBoundingClientRect().right,
        previewBelowSender: preview.getBoundingClientRect().top >= senderBox.bottom,
      };
    });
    expect(measured.alignItems).toBe("baseline");
    expect(measured.caretDisplay).not.toBe("none");
    expect(measured.inlineInset).toBeGreaterThan(0);
    expect(measured.partsInset).toBeGreaterThan(0);
    expect(measured.previewBelowSender).toBe(true);
  });

  it("renders the identifiers as one label and value grid", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("records"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      const grid = document.querySelector<HTMLElement>(".step-identity-grid")!;
      const terms = [...grid.querySelectorAll<HTMLElement>(":scope > dt")];
      const values = [...grid.querySelectorAll<HTMLElement>(":scope > dd")];
      const rights = values.map((value) => value.getBoundingClientRect().right);
      return {
        count: terms.length,
        sameCount: terms.length === values.length,
        columns: getComputedStyle(grid).gridTemplateColumns.split(" ").length,
        rightAligned: Math.max(...rights) - Math.min(...rights) < 0.5,
        valueAfterLabel: values.every((value, index) => value.getBoundingClientRect().left > terms[index]!.getBoundingClientRect().right),
      };
    });
    expect(measured.count).toBeGreaterThan(0);
    expect(measured.sameCount).toBe(true);
    expect(measured.columns).toBe(2);
    expect(measured.rightAligned).toBe(true);
    expect(measured.valueAfterLabel).toBe(true);
  });

  it("contains a long unbroken message of the full context at the code scale", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("records"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      document.querySelector<HTMLDetailsElement>(".step-records .step-full-context-card")!.open = true;
      const records = document.querySelector<HTMLElement>(".step-records")!.getBoundingClientRect();
      const lines = document.querySelector<HTMLElement>(".step-records .task-context-lines")!;
      const box = lines.getBoundingClientRect();
      return { contained: box.left >= records.left && box.right <= records.right, overflow: lines.scrollWidth > lines.clientWidth, fontFamily: getComputedStyle(lines).fontFamily };
    });
    expect(measured.contained).toBe(true);
    expect(measured.overflow).toBe(false);
    expect(measured.fontFamily).toContain("Mono");
  });

  it("gives every record the same label treatment", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("records"), viewport: VIEWPORT });
    const treatments = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>(".step-records > * .step-block-label")].map((label) => {
      const style = getComputedStyle(label);
      return [style.fontSize, style.color, style.fontWeight, style.textTransform].join("|");
    }));
    expect(treatments.length).toBeGreaterThan(2);
    expect(new Set(treatments).size).toBe(1);
  });
});

describe("a changed Handle's fields", () => {
  const renderStyledPage = useStyledPage();

  it("line up every value whatever the length of its own label", async () => {
    const markup = renderToStaticMarkup(createElement(HandleDeltaDetail, {
      workItem: { displayName: (id: string) => id },
      item: {
        public_path: "report", kind: "added",
        current: { public_path: "report", handle_type: "File", lifecycle_kind: "resource", state: { kind: "file", reference: "present", summary: "open", identity: { path: "workspace/report.md", lifecycle_stage: "durable_control", goal: "Greet the user, then suspend until the next request." } } },
      },
    }));
    const page = await renderStyledPage({ markup, viewport: { width: 720, height: 720 } });
    const measured = await page.evaluate(() => {
      const values = [...document.querySelectorAll<HTMLElement>(".step-handle-field-value")].map((value) => value.getBoundingClientRect().left);
      return { count: values.length, spread: Math.max(...values) - Math.min(...values) };
    });
    expect(measured.count).toBeGreaterThan(1);
    expect(measured.spread).toBeLessThan(0.5);
  });
});

describe("Step dialog geometry", () => {
  const renderStyledPage = useStyledPage();
  const measure = () => {
    const box = (selector: string) => {
      const node = document.querySelector<HTMLElement>(selector);
      if (node === null) return null;
      const rect = node.getBoundingClientRect();
      if (rect.width === 0) return null;
      return { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom, width: rect.width, height: rect.height, scrollWidth: node.scrollWidth, clientWidth: node.clientWidth, scrollHeight: node.scrollHeight, clientHeight: node.clientHeight };
    };
    return { surface: box(".step-dialog"), head: box(".step-dialog-head h2"), code: box(".step-detail-code"), pre: box(".step-detail-code .code-block-pre"), side: box(".step-detail-side"), output: box(".step-detail-output"), changes: box(".step-detail-changes"), tabs: box(".step-detail-tabs"), foot: box(".step-detail-foot"), root: { scrollWidth: document.documentElement.scrollWidth, innerWidth, innerHeight } };
  };

  it("is one screen at 1440: code beside the tabs at the approved ratio, one title line", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("output"), viewport: { width: 1440, height: 900 } });
    const measured = await page.evaluate(measure);
    expect(measured.surface?.width).toBe(1240);
    expect(measured.surface?.height).toBeLessThanOrEqual(820);
    expect((measured.code?.width ?? 0) / (measured.side?.width ?? 1)).toBeCloseTo(1.15, 1);
    expect(measured.tabs?.top).toBe(measured.side?.top);
    expect(measured.foot).toBeNull();
    expect(measured.head?.height).toBeLessThan(30);
    expect(measured.pre?.scrollHeight).toBeGreaterThan(measured.pre?.clientHeight ?? 0);
    expect(measured.side?.scrollWidth).toBeLessThanOrEqual(measured.side?.clientWidth ?? 0);
  });

  it("swaps only the right pane for the records", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("records"), viewport: { width: 1440, height: 900 } });
    const measured = await page.evaluate(measure);
    expect(measured.output).toBeNull();
    expect(measured.changes).toBeNull();
    expect(measured.code).not.toBeNull();
  });

  it.each(["output", "changes", "records"] as const)("fills 390 with the code above the %s tab and never overflows sideways", async (pane) => {
    const page = await renderStyledPage({ markup: dialogMarkup(pane), viewport: { width: 390, height: 844 } });
    const measured = await page.evaluate(measure);
    expect(measured.surface).toMatchObject({ left: 0, top: 0, width: 390, height: 844 });
    expect(measured.root.scrollWidth).toBeLessThanOrEqual(390);
    expect(measured.tabs?.scrollWidth).toBeLessThanOrEqual(measured.tabs?.clientWidth ?? 0);
    expect(measured.code?.bottom).toBeLessThanOrEqual(measured.tabs?.top ?? 0);
    expect(measured.output !== null).toBe(pane === "output");
    expect(measured.changes !== null).toBe(pane === "changes");
    expect(measured.side?.scrollWidth).toBeLessThanOrEqual(measured.side?.clientWidth ?? 0);
  });

  it("starts every step list row at one left edge, whatever its number or status", async () => {
    const rows: StepListRow[] = [
      { stepId: "a", number: 1, label: "Read", searchText: "read", tone: "done", tokens: 12 },
      { stepId: "b", number: 148, label: unbroken, searchText: "x", tone: "danger", tokens: 123456 },
    ];
    const markup = renderToStaticMarkup(createElement(StepDetailHead, { title: "Step", position: "148 / 148", pickerOpen: true, onTogglePicker: noop }, createElement(StepDetailPicker, { rows, currentStepId: "b", hasNextPage: false, isFetching: false, isError: false, onFetchNextPage: noop, onPick: noop, onClose: noop, triggerRef: { current: null } })));
    const page = await renderStyledPage({ markup, harnessStyles: "body { position: relative; width: 900px; height: 500px; }", viewport: { width: 1000, height: 600 } });
    const measured = await page.evaluate(() => {
      const list = document.querySelector<HTMLElement>(".step-picker-list")!;
      return { list: { scrollWidth: list.scrollWidth, clientWidth: list.clientWidth }, labels: [...document.querySelectorAll(".step-picker-label")].map((node) => node.getBoundingClientRect().left), rows: [...document.querySelectorAll(".step-picker-row")].map((node) => node.getBoundingClientRect().width) };
    });
    expect(new Set(measured.labels).size).toBe(1);
    expect(new Set(measured.rows).size).toBe(1);
    expect(measured.list.scrollWidth).toBeLessThanOrEqual(measured.list.clientWidth);
  });
});

describe("Step code wrap", () => {
  const renderStyledPage = useStyledPage();
  const VIEWPORT = { width: 1280, height: 900 };

  it("keeps one source line per row and the copy button clear of the code by default", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("output"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      const pre = document.querySelector<HTMLElement>(".step-detail-code .code-block-pre")!;
      const first = document.querySelector<HTMLElement>(".step-detail-code [data-code-line='1']")!;
      const copy = document.querySelector<HTMLElement>(".step-detail-code .code-block-copy")!;
      const lineHeight = Number.parseFloat(getComputedStyle(first).lineHeight);
      return {
        scrolls: pre.scrollWidth > pre.clientWidth,
        rows: Math.round(first.getBoundingClientRect().height / lineHeight),
        copyBottom: copy.getBoundingClientRect().bottom,
        preTop: pre.getBoundingClientRect().top,
      };
    });
    expect(measured.scrolls).toBe(true);
    expect(measured.rows).toBe(1);
    expect(measured.copyBottom).toBeLessThanOrEqual(measured.preTop);
  });

  it("wraps a long line under one number, its continuation rows clear of the gutter", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("output"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      document.querySelector(".step-detail-code .code-block")!.classList.add("is-wrapped");
      const pre = document.querySelector<HTMLElement>(".step-detail-code .code-block-pre")!;
      const line = document.querySelector<HTMLElement>(".step-detail-code [data-code-line='1']")!;
      const second = document.querySelector<HTMLElement>(".step-detail-code [data-code-line='2']")!;
      const range = document.createRange();
      range.selectNodeContents(line);
      const rects = [...range.getClientRects()];
      const lineBox = line.getBoundingClientRect();
      const lineHeight = Number.parseFloat(getComputedStyle(line).lineHeight);
      const gutter = Number.parseFloat(getComputedStyle(line).paddingInlineStart);
      return {
        overflow: pre.scrollWidth - pre.clientWidth,
        rows: Math.round(lineBox.height / lineHeight),
        secondRows: Math.round(second.getBoundingClientRect().height / lineHeight),
        textStarts: rects.map((rect) => rect.left - lineBox.left).filter((left) => left >= 0),
        gutter,
      };
    });
    expect(measured.overflow).toBeLessThanOrEqual(0);
    expect(measured.rows).toBeGreaterThan(1);
    expect(measured.secondRows).toBe(1);
    expect(Math.min(...measured.textStarts)).toBeGreaterThanOrEqual(measured.gutter - 1);
  });
});
