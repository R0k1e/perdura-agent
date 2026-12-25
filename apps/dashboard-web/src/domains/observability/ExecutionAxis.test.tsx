// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import {
  ExecutionAxis,
  ExecutionChannel,
  ExecutionTotals,
  buildExecutionAxis,
  type ExecutionAxisItem,
} from "./ExecutionAxis";
import type { UsageTotalsViewOutput } from "@/generated/ui/schemas";

const ITEMS: readonly ExecutionAxisItem[] = [
  {
    id: "turn:0",
    label: "Turn #1",
    shortLabel: "#1",
    status: "succeeded",
    inputTokens: 1_000,
    cachedInputTokens: 600,
    uncachedInputTokens: 400,
    outputTokens: 200,
    modelMs: 400,
    codeMs: 500,
    error: null,
    operationCount: 2,
    failedOperationCount: 0,
    detailNote: "Load ledger",
  },
  {
    id: "turn:1",
    label: "Turn #2",
    shortLabel: "#2",
    status: "failed",
    inputTokens: null,
    cachedInputTokens: null,
    uncachedInputTokens: null,
    outputTokens: null,
    modelMs: null,
    codeMs: 250,
    error: "ValueError: ledger locked",
    operationCount: 1,
    failedOperationCount: 1,
    detailNote: "Parse rows",
  },
  {
    id: "turn:2",
    label: "Turn #3",
    shortLabel: "#3",
    status: "cancelled",
    inputTokens: 800,
    cachedInputTokens: 300,
    uncachedInputTokens: 500,
    outputTokens: 50,
    modelMs: 300,
    codeMs: null,
    error: null,
    operationCount: 0,
    failedOperationCount: 0,
    detailNote: null,
  },
  {
    id: "turn:3",
    label: "Turn #4",
    shortLabel: "#4",
    status: "running",
    inputTokens: null,
    cachedInputTokens: null,
    uncachedInputTokens: null,
    outputTokens: null,
    modelMs: null,
    codeMs: null,
    error: null,
    operationCount: 0,
    failedOperationCount: 0,
    detailNote: null,
  },
];

afterEach(() => {
  setLocale(Locale.EN);
  document.body.innerHTML = "";
});

describe("ExecutionAxis", () => {
  it("keeps unrecorded measurements as null gaps rather than zero", () => {
    const tokenColumns = buildExecutionAxis(ITEMS, ExecutionChannel.TOKENS);
    expect(tokenColumns[0]?.total).toBe(1_200);
    expect(tokenColumns[1]?.segments).toBeNull();
    expect(tokenColumns[1]?.total).toBeNull();
    expect(tokenColumns[3]?.segments).toBeNull();

    const durationColumns = buildExecutionAxis(ITEMS, ExecutionChannel.DURATION);
    expect(durationColumns[0]?.total).toBe(900);
    expect(durationColumns[1]?.segments).toEqual([{ key: "code", value: 250 }]);
    expect(durationColumns[3]?.segments).toBeNull();

    // Never compute uncached tokens in the browser when the server did not state them.
    const serverSplitOmitted: readonly ExecutionAxisItem[] = [
      {
        ...ITEMS[0]!,
        id: "turn:no-split",
        inputTokens: 1_000,
        cachedInputTokens: null,
        uncachedInputTokens: null,
        outputTokens: null,
      },
      {
        ...ITEMS[0]!,
        id: "turn:cached-only",
        inputTokens: 1_000,
        cachedInputTokens: 600,
        uncachedInputTokens: null,
        outputTokens: 200,
      },
    ];
    const noSplitColumns = buildExecutionAxis(serverSplitOmitted, ExecutionChannel.TOKENS);
    expect(noSplitColumns[0]?.segments).toBeNull();
    expect(noSplitColumns[0]?.total).toBeNull();
    expect(noSplitColumns[1]?.segments).toEqual([
      { key: "cached", value: 600 },
      { key: "output", value: 200 },
    ]);
  });

  it("distinguishes failed, cancelled and running states by form and shows hover/focus numbers and keyboard open", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const onSelectItem = vi.fn();
    const onSelectChannel = vi.fn();
    const onLoadMore = vi.fn();

    await act(async () => {
      root.render(
        <ExecutionAxis
          channel={ExecutionChannel.TOKENS}
          hasMore
          items={ITEMS}
          onLoadMore={onLoadMore}
          onSelectChannel={onSelectChannel}
          onSelectItem={onSelectItem}
          selectedId={null}
          totalCount={2_000}
        />,
      );
    });

    // Distinct forms for failed (hatched + diamond), cancelled (dotted + circle-slash), running (dashed + triangle).
    expect(container.querySelector('[data-axis-item="turn:1"]')?.getAttribute("data-axis-form")).toBe("failed");
    expect(container.querySelector('[data-axis-item="turn:2"]')?.getAttribute("data-axis-form")).toBe("cancelled");
    expect(container.querySelector('[data-axis-item="turn:3"]')?.getAttribute("data-axis-form")).toBe("running");
    expect(container.querySelector('[data-axis-item="turn:1"] .observability-axis-glyph.is-failed')).not.toBeNull();
    expect(container.querySelector('[data-axis-item="turn:2"] .observability-axis-glyph.is-cancelled')).not.toBeNull();
    expect(container.querySelector('[data-axis-item="turn:3"] .observability-axis-glyph.is-running')).not.toBeNull();

    // Unknown turns draw an explicit dash gap rather than a zero bar.
    expect(container.querySelector('[data-axis-item="turn:1"] .observability-axis-gap')?.textContent).toBe("—");

    // Chart svg exposes its interactive child bars via role="group", not role="img",
    // and uses one roving tab stop across all bars instead of one per bar.
    const svg = container.querySelector(".observability-axis-svg");
    expect(svg?.getAttribute("role")).toBe("group");

    // Focusing a bar updates the live readout with its exact figures, and Enter opens it.
    const bands = [...container.querySelectorAll<SVGRectElement>(".observability-axis-band")];
    expect(bands).toHaveLength(4);
    expect(bands.map((band) => band.getAttribute("tabindex"))).toEqual(["0", "-1", "-1", "-1"]);
    await act(async () => {
      bands[0]!.focus();
    });
    const readout = container.querySelector(".observability-axis-readout");
    expect(readout?.textContent).toContain("1.0K");
    expect(readout?.textContent).toContain("600");
    expect(readout?.textContent).toContain("200");
    expect(readout?.textContent).toContain("400ms");
    expect(readout?.textContent).toContain("500ms");

    // ArrowRight moves focus and the single tab stop to turn:1 and shows unknown tokens as — and its error text.
    await act(async () => {
      bands[0]!.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
    });
    expect(document.activeElement).toBe(bands[1]);
    expect(bands.map((band) => band.getAttribute("tabindex"))).toEqual(["-1", "0", "-1", "-1"]);
    expect(readout?.textContent).toContain("ValueError: ledger locked");

    await act(async () => {
      bands[1]!.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(onSelectItem).toHaveBeenCalledWith("turn:1");

    // Long execution paging shows total count and calls onLoadMore.
    expect(container.textContent).toContain(t("observability.executionAxis.showingCount", { shown: "4", total: "2,000" }));
    const loadMore = [...container.querySelectorAll<HTMLButtonElement>("button")].find(
      (button) => button.textContent === t("observability.executionAxis.loadMore"),
    );
    await act(async () => {
      loadMore?.click();
    });
    expect(onLoadMore).toHaveBeenCalledTimes(1);

    await act(async () => {
      root.unmount();
    });
  });

  it("renders server-computed totals with currency and unknown markers in English and Chinese", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);

    const usage: UsageTotalsViewOutput = {
      model_call_count: 3,
      unmeasured_call_count: 0,
      input_tokens: 2_400,
      cached_input_tokens: 1_600,
      cache_write_input_tokens: 100,
      uncached_input_tokens: 800,
      output_tokens: 160,
      cache_hit_count: 2,
      cache_hit_rate: 0.667,
      total_cost: 0.0425,
      cost_basis: "estimated",
      includes_subscription: false,
    };

    await act(async () => {
      root.render(<ExecutionTotals usage={usage} modelMs={1_500} codeMs={null} />);
    });

    expect(container.textContent).toContain("2.4K");
    expect(container.textContent).toContain("1.6K");
    expect(container.textContent).toContain("160");
    expect(container.textContent).toContain("$0.0425");
    expect(container.textContent).toContain("1.5s");
    // Unrecorded code time renders as — rather than 0.
    const metrics = [...container.querySelectorAll(".metric")];
    const codeMetric = metrics.find((node) => node.textContent?.includes(t("observability.runDetail.codeTimeLabel")));
    expect(codeMetric?.querySelector("strong")?.textContent).toBe("—");

    // Switch to Simplified Chinese and verify localized labels render.
    setLocale(Locale.ZH_CN);
    await act(async () => {
      root.render(
        <ExecutionTotals
          usage={{ ...usage, model_call_count: 2, unmeasured_call_count: 2, cost_basis: "none", total_cost: 0 }}
          modelMs={null}
          codeMs={0}
        />,
      );
    });
    expect(container.textContent).toContain("输入 Token");
    expect(container.textContent).toContain("花费");
    expect(container.textContent).toContain("无定价");
    expect(container.textContent).toContain("0 毫秒");

    await act(async () => {
      root.unmount();
    });
  });
});
