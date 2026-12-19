// @vitest-environment node

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "@/styles/testUtils";
import { recordedCodeRunDetail, recordedOperation } from "@/__tests__/codeRunRecords";
import { DashboardCodeRunFilesView, DashboardCodeRunPromptView } from "@/generated/ui/schemas";
import { CodeRunDetailBody, type CodeRunDetailPaneKey } from "./CodeRunDetailBody";
import { CodeRunDetailHead } from "./CodeRunDetailDialog";
import { CodeRunDetailPicker } from "./CodeRunDetailPicker";
import type { CodeRunListRow } from "./codeRunDetailModel";

const noop = () => undefined;
const unbroken = `value_${"recorded_".repeat(40)}`;
const detail = recordedCodeRunDetail({
  title: unbroken, work_item_transitions: [{ work_item_id: unbroken, transition: "completed" }],
  operations: [
    recordedOperation({ operation_id: "outer", name: unbroken, args_excerpt: JSON.stringify({ command: unbroken }), result_excerpt: unbroken, source_line: 2, duration_ms: 42 }),
    recordedOperation({ operation_id: "inner", parent_operation_id: "outer", outcome: "failed", error_summary: unbroken }),
  ],
}, { code: `print('${unbroken}')\n${"x = 1\n".repeat(90)}`, value: unbroken, stdout: { text: unbroken, omitted_characters: 0 } });
const files = DashboardCodeRunFilesView.parse({ context_id: "c", code_run_id: "s", touched_file_count: 1, touched_files_truncated: false, touched_files: [{ path: `/recorded/${unbroken}`, touch_count: 1, directions: ["write"], operation_ids: ["outer"], location: null }], changes: [] });
const prompt = DashboardCodeRunPromptView.parse({ context_id: "c", code_run_id: "s", messages: [{ role: "user", content: `https://example.test/${"unbroken".repeat(80)}?payload=${"x".repeat(400)}`, tool_calls: [], tool_call_id: null }] });

// The whole dialog as production composes it; only the data is a fixture.
function dialogMarkup(pane: CodeRunDetailPaneKey) {
  return renderToStaticMarkup(createElement(AppDialog, {
    open: true, onClose: noop, title: unbroken, className: "code-run-dialog", bodyClassName: "code-run-dialog-body",
    headerContent: createElement(CodeRunDetailHead, { title: unbroken, position: "148 / 148", pickerOpen: false, onTogglePicker: noop }),
  }, createElement(CodeRunDetailBody, {
    connectionId: "remote", pane, onPaneChange: noop, inferenceName: "Inference",
    detailQuery: { data: detail, isLoading: false },
    filesQuery: { data: files, isLoading: false },
    promptQuery: { data: prompt, isLoading: false }, promptRequested: true, onRequestPrompt: noop,
    workItemGoal: () => unbroken, onOpenWorkItem: noop, onOpenInference: noop, onOpenFile: noop,
  })));
}

describe("CodeRun Run details", () => {
  const renderStyledPage = useStyledPage();
  const VIEWPORT = { width: 1440, height: 900 };

  it("never sets a record's label above the dialog's title", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("records"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      const read = (selector: string) => {
        const style = getComputedStyle(document.querySelector(selector)!);
        return { size: Number.parseFloat(style.fontSize), weight: Number.parseInt(style.fontWeight, 10) };
      };
      return { marker: read(".code-run-records .code-run-heading"), title: read(".code-run-dialog-head h2") };
    });
    expect(measured.marker.size).toBeLessThan(measured.title.size);
    expect(measured.marker.weight).toBeLessThanOrEqual(measured.title.weight);
  });

  it("renders the identifiers as one label and value grid", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("records"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      const grid = document.querySelector<HTMLElement>(".code-run-identity-grid")!;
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

  it("contains a long unbroken message of the recorded prompt at the code scale", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("records"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      const records = document.querySelector<HTMLElement>(".code-run-records")!.getBoundingClientRect();
      const lines = document.querySelector<HTMLElement>(".code-run-records .code-run-prompt-text")!;
      const box = lines.getBoundingClientRect();
      return { contained: box.left >= records.left && box.right <= records.right, overflow: lines.scrollWidth > lines.clientWidth, fontFamily: getComputedStyle(lines).fontFamily };
    });
    expect(measured.contained).toBe(true);
    expect(measured.overflow).toBe(false);
    expect(measured.fontFamily).toContain("Mono");
  });
});

describe("CodeRun dialog geometry", () => {
  const renderStyledPage = useStyledPage();
  const measure = () => {
    const box = (selector: string) => {
      const node = document.querySelector<HTMLElement>(selector);
      if (node === null) return null;
      const rect = node.getBoundingClientRect();
      if (rect.width === 0) return null;
      return { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom, width: rect.width, height: rect.height, scrollWidth: node.scrollWidth, clientWidth: node.clientWidth, scrollHeight: node.scrollHeight, clientHeight: node.clientHeight };
    };
    return { surface: box(".code-run-dialog"), head: box(".code-run-dialog-head h2"), code: box(".code-run-detail-code"), pre: box(".code-run-detail-code .code-block-pre"), side: box(".code-run-detail-side"), tabs: box(".code-run-detail-tabs"), root: { scrollWidth: document.documentElement.scrollWidth, innerWidth, innerHeight } };
  };

  it("is one screen at 1440: code beside the tabs at the approved ratio, one title line", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("output"), viewport: { width: 1440, height: 900 } });
    const measured = await page.evaluate(measure);
    expect(measured.surface?.width).toBe(1240);
    expect(measured.surface?.height).toBeLessThanOrEqual(820);
    expect((measured.code?.width ?? 0) / (measured.side?.width ?? 1)).toBeCloseTo(1.15, 1);
    expect(measured.tabs?.top).toBe(measured.side?.top);
    expect(measured.head?.height).toBeLessThan(30);
    expect(measured.pre?.scrollHeight).toBeGreaterThan(measured.pre?.clientHeight ?? 0);
    expect(measured.side?.scrollWidth).toBeLessThanOrEqual(measured.side?.clientWidth ?? 0);
  });

  it.each(["output", "changes", "records"] as const)("fills 390 with the code above the %s tab and never overflows sideways", async (pane) => {
    const page = await renderStyledPage({ markup: dialogMarkup(pane), viewport: { width: 390, height: 844 } });
    const measured = await page.evaluate(measure);
    expect(measured.surface).toMatchObject({ left: 0, top: 0, width: 390, height: 844 });
    expect(measured.root.scrollWidth).toBeLessThanOrEqual(390);
    expect(measured.tabs?.scrollWidth).toBeLessThanOrEqual(measured.tabs?.clientWidth ?? 0);
    expect(measured.code?.bottom).toBeLessThanOrEqual(measured.tabs?.top ?? 0);
    expect(measured.side?.scrollWidth).toBeLessThanOrEqual(measured.side?.clientWidth ?? 0);
  });

  it("starts every CodeRun list row at one left edge, whatever its number or status", async () => {
    const rows: CodeRunListRow[] = [
      { codeRunId: "a", number: 1, label: "Read", searchText: "read", status: "succeeded", tone: "done", tokens: 12 },
      { codeRunId: "b", number: 148, label: unbroken, searchText: "x", status: "failed", tone: "danger", tokens: 123456 },
    ];
    const markup = renderToStaticMarkup(createElement(CodeRunDetailHead, { title: "CodeRun", position: "148 / 148", pickerOpen: true, onTogglePicker: noop }, createElement(CodeRunDetailPicker, { rows, currentCodeRunId: "b", hasNextPage: false, isFetching: false, isError: false, onFetchNextPage: noop, onPick: noop, onClose: noop, triggerRef: { current: null } })));
    const page = await renderStyledPage({ markup, harnessStyles: "body { position: relative; width: 900px; height: 500px; }", viewport: { width: 1000, height: 600 } });
    const measured = await page.evaluate(() => {
      const list = document.querySelector<HTMLElement>(".code-run-picker-list")!;
      return { list: { scrollWidth: list.scrollWidth, clientWidth: list.clientWidth }, labels: [...document.querySelectorAll(".code-run-picker-label")].map((node) => node.getBoundingClientRect().left), rows: [...document.querySelectorAll(".code-run-picker-row")].map((node) => node.getBoundingClientRect().width) };
    });
    expect(new Set(measured.labels).size).toBe(1);
    expect(new Set(measured.rows).size).toBe(1);
    expect(measured.list.scrollWidth).toBeLessThanOrEqual(measured.list.clientWidth);
  });
});

describe("CodeRun code wrap", () => {
  const renderStyledPage = useStyledPage();
  const VIEWPORT = { width: 1280, height: 900 };

  it("keeps one source line per row and the copy button clear of the code by default", async () => {
    const page = await renderStyledPage({ markup: dialogMarkup("output"), viewport: VIEWPORT });
    const measured = await page.evaluate(() => {
      const pre = document.querySelector<HTMLElement>(".code-run-detail-code .code-block-pre")!;
      const first = document.querySelector<HTMLElement>(".code-run-detail-code [data-code-line='1']")!;
      const copy = document.querySelector<HTMLElement>(".code-run-detail-code .code-block-copy")!;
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
      document.querySelector(".code-run-detail-code .code-block")!.classList.add("is-wrapped");
      const pre = document.querySelector<HTMLElement>(".code-run-detail-code .code-block-pre")!;
      const line = document.querySelector<HTMLElement>(".code-run-detail-code [data-code-line='1']")!;
      const second = document.querySelector<HTMLElement>(".code-run-detail-code [data-code-line='2']")!;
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
