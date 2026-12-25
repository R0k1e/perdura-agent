import { useId, useRef, useState } from "react";
import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { hint } from "@/primitives/tooltip";
import type { UsageTotalsViewOutput } from "@/generated/ui/schemas";
import {
  Metric,
  UNKNOWN_VALUE,
  fmtDurationMs,
  fmtNum,
  fmtPercent,
  fmtTokenOrUnknown,
  fmtTokens,
  shownCost,
} from "./SystemViewPrimitives";

export enum ExecutionChannel {
  TOKENS = "tokens",
  OUTPUT = "output",
  DURATION = "duration",
}

export type ExecutionAxisStatus =
  | "running"
  | "queued"
  | "waiting"
  | "cancelling"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "interrupted"
  | "needs_decision"
  | "unreadable";

export type ExecutionAxisItem = Readonly<{
  id: string;
  label: string;
  shortLabel: string;
  status: ExecutionAxisStatus;
  // Absent when the provider or runtime recorded no measurement; never 0 for unknown.
  inputTokens: number | null;
  cachedInputTokens: number | null;
  uncachedInputTokens: number | null;
  outputTokens: number | null;
  modelMs: number | null;
  codeMs: number | null;
  error: string | null;
  operationCount: number;
  failedOperationCount: number;
  detailNote: string | null;
}>;

export type ChannelSeries = {
  readonly key: string;
  readonly labelKey: TranslationKey;
  readonly swatchClass: string;
};

export type StatusForm = "succeeded" | "failed" | "cancelled" | "running";

export type ExecutionAxisColumn = {
  readonly item: ExecutionAxisItem;
  readonly form: StatusForm;
  // Absent, not zero: an inference whose measurement was never recorded leaves a gap.
  readonly segments: readonly { readonly key: string; readonly value: number }[] | null;
  readonly total: number | null;
};

const CHANNEL_SERIES: Record<ExecutionChannel, readonly ChannelSeries[]> = {
  [ExecutionChannel.TOKENS]: [
    { key: "cached", labelKey: "observability.executionAxis.series.cachedInput", swatchClass: "ramp-tokens-1" },
    { key: "uncached", labelKey: "observability.executionAxis.series.uncachedInput", swatchClass: "ramp-tokens-2" },
    { key: "output", labelKey: "observability.executionAxis.series.output", swatchClass: "ramp-tokens-3" },
  ],
  [ExecutionChannel.OUTPUT]: [
    { key: "output", labelKey: "observability.executionAxis.series.output", swatchClass: "ramp-tokens-3" },
  ],
  [ExecutionChannel.DURATION]: [
    { key: "model", labelKey: "observability.executionAxis.series.modelTime", swatchClass: "ramp-duration-2" },
    { key: "code", labelKey: "observability.executionAxis.series.codeTime", swatchClass: "ramp-duration-3" },
  ],
};

const CHANNEL_LABEL_KEY: Record<ExecutionChannel, TranslationKey> = {
  [ExecutionChannel.TOKENS]: "observability.executionAxis.channel.tokens",
  [ExecutionChannel.OUTPUT]: "observability.executionAxis.channel.output",
  [ExecutionChannel.DURATION]: "observability.executionAxis.channel.duration",
};

const STATUS_LABEL_KEY: Record<ExecutionAxisStatus, TranslationKey> = {
  running: "observability.executionAxis.status.running",
  queued: "observability.executionAxis.status.queued",
  waiting: "observability.executionAxis.status.waiting",
  cancelling: "observability.executionAxis.status.cancelling",
  succeeded: "observability.executionAxis.status.succeeded",
  failed: "observability.executionAxis.status.failed",
  cancelled: "observability.executionAxis.status.cancelled",
  interrupted: "observability.executionAxis.status.interrupted",
  needs_decision: "observability.executionAxis.status.needs_decision",
  unreadable: "observability.executionAxis.status.unreadable",
};

export function statusFormOf(status: ExecutionAxisStatus): StatusForm {
  if (status === "failed" || status === "interrupted" || status === "unreadable") return "failed";
  if (status === "cancelled") return "cancelled";
  if (status === "running" || status === "queued" || status === "waiting" || status === "cancelling") return "running";
  return "succeeded";
}

function tokenSegments(item: ExecutionAxisItem): ExecutionAxisColumn["segments"] {
  const parts: { readonly key: string; readonly value: number }[] = [];
  if (item.cachedInputTokens !== null) {
    parts.push({ key: "cached", value: item.cachedInputTokens });
  }
  if (item.uncachedInputTokens !== null) {
    parts.push({ key: "uncached", value: item.uncachedInputTokens });
  }
  if (item.outputTokens !== null) {
    parts.push({ key: "output", value: item.outputTokens });
  }
  return parts.length === 0 ? null : parts;
}

function outputSegments(item: ExecutionAxisItem): ExecutionAxisColumn["segments"] {
  if (item.outputTokens === null) {
    return null;
  }
  return [{ key: "output", value: item.outputTokens }];
}

function durationSegments(item: ExecutionAxisItem): ExecutionAxisColumn["segments"] {
  const parts: { readonly key: string; readonly value: number }[] = [];
  if (item.modelMs !== null) {
    parts.push({ key: "model", value: item.modelMs });
  }
  if (item.codeMs !== null) {
    parts.push({ key: "code", value: item.codeMs });
  }
  return parts.length === 0 ? null : parts;
}

function segmentsFor(item: ExecutionAxisItem, channel: ExecutionChannel): ExecutionAxisColumn["segments"] {
  if (channel === ExecutionChannel.TOKENS) return tokenSegments(item);
  if (channel === ExecutionChannel.OUTPUT) return outputSegments(item);
  return durationSegments(item);
}

export function buildExecutionAxis(
  items: readonly ExecutionAxisItem[],
  channel: ExecutionChannel,
): ExecutionAxisColumn[] {
  return items.map((item) => {
    const segments = segmentsFor(item, channel);
    return {
      item,
      form: statusFormOf(item.status),
      segments,
      total: segments === null ? null : segments.reduce((sum, segment) => sum + segment.value, 0),
    };
  });
}

const GEOMETRY = {
  left: 48,
  right: 12,
  top: 16,
  bottom: 42,
  height: 204,
  column: 54,
  bar: 28,
};

function formatAxisTick(channel: ExecutionChannel, value: number): string {
  if (channel === ExecutionChannel.DURATION) {
    return fmtDurationMs(value);
  }
  return fmtTokens(value);
}

function itemTooltip(item: ExecutionAxisItem): string {
  const lines = [
    `${item.label} · ${t(STATUS_LABEL_KEY[item.status])}`,
    t("observability.executionAxis.readoutContext", {
      input: fmtTokenOrUnknown(item.inputTokens),
      cached: fmtTokenOrUnknown(item.cachedInputTokens),
    }),
    t("observability.executionAxis.readoutOutput", {
      output: fmtTokenOrUnknown(item.outputTokens),
    }),
    t("observability.executionAxis.readoutModel", {
      duration: fmtDurationMs(item.modelMs),
    }),
    t("observability.executionAxis.readoutCode", {
      duration: fmtDurationMs(item.codeMs),
    }),
  ];
  if (item.operationCount > 0) {
    lines.push(
      t("observability.executionAxis.readoutOperations", {
        count: fmtNum(item.operationCount),
        failed: fmtNum(item.failedOperationCount),
      }),
    );
  }
  if (item.detailNote) {
    lines.push(item.detailNote);
  }
  if (item.error) {
    lines.push(item.error);
  }
  return lines.join("\n");
}

function StatusGlyph({ form, cx, cy }: { form: StatusForm; cx: number; cy: number }) {
  if (form === "failed") {
    return (
      <g className="observability-axis-glyph is-failed" aria-hidden="true" pointerEvents="none">
        <polygon points={`${cx},${cy - 6} ${cx + 6},${cy} ${cx},${cy + 6} ${cx - 6},${cy}`} />
        <path d={`M ${cx - 2.3} ${cy - 2.3} L ${cx + 2.3} ${cy + 2.3} M ${cx + 2.3} ${cy - 2.3} L ${cx - 2.3} ${cy + 2.3}`} />
      </g>
    );
  }
  if (form === "cancelled") {
    return (
      <g className="observability-axis-glyph is-cancelled" aria-hidden="true" pointerEvents="none">
        <circle cx={cx} cy={cy} r={5.5} />
        <line x1={cx - 3.5} y1={cy + 3.5} x2={cx + 3.5} y2={cy - 3.5} />
      </g>
    );
  }
  if (form === "running") {
    return (
      <g className="observability-axis-glyph is-running" aria-hidden="true" pointerEvents="none">
        <polygon points={`${cx - 3.5},${cy - 5} ${cx + 5},${cy} ${cx - 3.5},${cy + 5}`} />
      </g>
    );
  }
  return null;
}

function StatusLegendMark({ form }: { form: Exclude<StatusForm, "succeeded"> }) {
  return (
    <svg className="observability-axis-legend-glyph" width={14} height={14} viewBox="0 0 14 14" aria-hidden="true">
      <StatusGlyph form={form} cx={7} cy={7} />
    </svg>
  );
}

export function ExecutionAxis({
  items,
  totalCount,
  channel,
  selectedId,
  onSelectChannel,
  onSelectItem,
  hasMore = false,
  loadingMore = false,
  onLoadMore,
}: {
  items: readonly ExecutionAxisItem[];
  totalCount?: number;
  channel: ExecutionChannel;
  selectedId: string | null;
  onSelectChannel: (channel: ExecutionChannel) => void;
  onSelectItem: (id: string) => void;
  hasMore?: boolean;
  loadingMore?: boolean;
  onLoadMore?: () => void;
}) {
  const patternBase = useId().replace(/:/gu, "");
  const failedPatternId = `${patternBase}-failed`;
  const runningPatternId = `${patternBase}-running`;
  const bandRefs = useRef<(SVGRectElement | null)[]>([]);
  const [inspectedId, setInspectedId] = useState<string | null>(null);
  const [activeId, setActiveId] = useState<string | null>(null);

  const columns = buildExecutionAxis(items, channel);
  const series = CHANNEL_SERIES[channel];
  const width = Math.max(240, GEOMETRY.left + GEOMETRY.right + columns.length * GEOMETRY.column);
  const innerHeight = GEOMETRY.height - GEOMETRY.top - GEOMETRY.bottom;
  const baseline = GEOMETRY.top + innerHeight;
  const peak = Math.max(1, ...columns.map((column) => column.total ?? 0));
  const centreOf = (index: number) => GEOMETRY.left + index * GEOMETRY.column + GEOMETRY.column / 2;

  const activeItem =
    items.find((item) => item.id === inspectedId) ??
    items.find((item) => item.id === selectedId) ??
    null;

  const activeBandIndex = (() => {
    if (columns.length === 0) return -1;
    const candidate = activeId ?? selectedId;
    if (candidate !== null) {
      const found = columns.findIndex((column) => column.item.id === candidate);
      if (found >= 0) return found;
    }
    return 0;
  })();

  const presentForms = new Set(columns.map((column) => column.form));
  const moveFocus = (nextIndex: number) => {
    const clamped = Math.max(0, Math.min(columns.length - 1, nextIndex));
    const target = columns[clamped];
    if (target !== undefined) {
      setActiveId(target.item.id);
      setInspectedId(target.item.id);
    }
    bandRefs.current[clamped]?.focus();
  };

  return (
    <Grid columns="single" gap="normal" className="observability-axis">
      <Cluster justify="space-between" gap="normal" className="observability-axis-controls">
        <Inline
          gap="tight"
          className="observability-channel-switch"
          role="group"
          aria-label={t("observability.executionAxis.channelAriaLabel")}
        >
          {Object.values(ExecutionChannel).map((option) => (
            <Button
              aria-pressed={option === channel}
              key={option}
              onClick={() => onSelectChannel(option)}
              size="sm"
              variant="chip"
            >
              {t(CHANNEL_LABEL_KEY[option])}
            </Button>
          ))}
        </Inline>
        <Cluster gap="normal" className="perdura-text-metadata observability-axis-legend">
          {series.map((entry) => (
            <Inline as="span" align="center" gap="tight" className="observability-axis-legend-item" key={entry.key}>
              <i className={entry.swatchClass} aria-hidden="true" />
              {t(entry.labelKey)}
            </Inline>
          ))}
          {presentForms.has("failed") ? (
            <Inline as="span" align="center" gap="tight" className="observability-axis-legend-item">
              <StatusLegendMark form="failed" />
              {t("observability.executionAxis.statusFormLegend.failed")}
            </Inline>
          ) : null}
          {presentForms.has("cancelled") ? (
            <Inline as="span" align="center" gap="tight" className="observability-axis-legend-item">
              <StatusLegendMark form="cancelled" />
              {t("observability.executionAxis.statusFormLegend.cancelled")}
            </Inline>
          ) : null}
          {presentForms.has("running") ? (
            <Inline as="span" align="center" gap="tight" className="observability-axis-legend-item">
              <StatusLegendMark form="running" />
              {t("observability.executionAxis.statusFormLegend.running")}
            </Inline>
          ) : null}
        </Cluster>
      </Cluster>

      {columns.length === 0 ? (
        <Text as="p" role="supporting" className="observability-empty-note">
          {t("observability.executionAxis.empty")}
        </Text>
      ) : (
        <div
          className="observability-axis-scroll"
          onMouseLeave={() => setInspectedId(null)}
        >
          <svg
            aria-label={t("observability.executionAxis.chartAriaLabel", {
              channel: t(CHANNEL_LABEL_KEY[channel]),
            })}
            className="observability-axis-svg"
            height={GEOMETRY.height}
            role="group"
            viewBox={`0 0 ${width} ${GEOMETRY.height}`}
            width={width}
          >
            <defs>
              <pattern
                id={failedPatternId}
                width={6}
                height={6}
                patternUnits="userSpaceOnUse"
                patternTransform="rotate(45)"
              >
                <line className="observability-axis-hatch-failed" x1={0} y1={0} x2={0} y2={6} strokeWidth={2} />
              </pattern>
              <pattern
                id={runningPatternId}
                width={6}
                height={6}
                patternUnits="userSpaceOnUse"
                patternTransform="rotate(-45)"
              >
                <line className="observability-axis-hatch-running" x1={0} y1={0} x2={0} y2={6} strokeWidth={2} />
              </pattern>
            </defs>

            {[0, 0.5, 1].map((ratio) => (
              <g key={ratio}>
                <line
                  className="observability-axis-gridline"
                  x1={GEOMETRY.left}
                  x2={width - GEOMETRY.right}
                  y1={GEOMETRY.top + innerHeight * ratio}
                  y2={GEOMETRY.top + innerHeight * ratio}
                />
                <text
                  className="observability-axis-tick"
                  x={4}
                  y={GEOMETRY.top + innerHeight * ratio + 4}
                >
                  {formatAxisTick(channel, Math.round(peak * (1 - ratio)))}
                </text>
              </g>
            ))}

            {columns.map((column, index) => {
              const centre = centreOf(index);
              const { item, form, segments, total } = column;
              const focused = selectedId === item.id || inspectedId === item.id;
              const detail = itemTooltip(item);
              const barX = centre - GEOMETRY.bar / 2;
              let cursor = baseline;
              const totalBarHeight =
                total === null ? 0 : Math.max(total > 0 ? 4 : 2, (total / peak) * innerHeight);
              const barTop = baseline - totalBarHeight;
              return (
                <g key={item.id} data-axis-item={item.id} data-axis-status={item.status} data-axis-form={form}>
                  <rect
                    ref={(node) => {
                      bandRefs.current[index] = node;
                    }}
                    aria-label={t("observability.executionAxis.openItem", {
                      label: item.label,
                      status: t(STATUS_LABEL_KEY[item.status]),
                    })}
                    className={`observability-axis-band${focused ? " is-focused" : ""}`}
                    height={innerHeight + 12}
                    onClick={() => {
                      setActiveId(item.id);
                      onSelectItem(item.id);
                    }}
                    onFocus={() => {
                      setActiveId(item.id);
                      setInspectedId(item.id);
                    }}
                    onBlur={() => setInspectedId((current) => (current === item.id ? null : current))}
                    onMouseEnter={() => setInspectedId(item.id)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        onSelectItem(item.id);
                      } else if (event.key === "ArrowRight") {
                        event.preventDefault();
                        moveFocus(index + 1);
                      } else if (event.key === "ArrowLeft") {
                        event.preventDefault();
                        moveFocus(index - 1);
                      } else if (event.key === "Home") {
                        event.preventDefault();
                        moveFocus(0);
                      } else if (event.key === "End") {
                        event.preventDefault();
                        moveFocus(columns.length - 1);
                      }
                    }}
                    rx={6}
                    role="button"
                    tabIndex={index === activeBandIndex ? 0 : -1}
                    width={GEOMETRY.column - 4}
                    x={GEOMETRY.left + index * GEOMETRY.column + 2}
                    y={GEOMETRY.top - 8}
                    {...hint(detail, "top")}
                  />

                  {segments === null ? (
                    <>
                      {form !== "succeeded" ? (
                        <rect
                          className={`observability-axis-frame is-${form}`}
                          fill={
                            form === "failed"
                              ? `url(#${failedPatternId})`
                              : form === "running"
                                ? `url(#${runningPatternId})`
                                : "none"
                          }
                          height={24}
                          pointerEvents="none"
                          rx={3}
                          width={GEOMETRY.bar}
                          x={barX}
                          y={baseline - 24}
                        />
                      ) : null}
                      <text
                        className="observability-axis-gap"
                        pointerEvents="none"
                        textAnchor="middle"
                        x={centre}
                        y={baseline - 6}
                      >
                        {UNKNOWN_VALUE}
                      </text>
                    </>
                  ) : (
                    <>
                      {segments.map((segment) => {
                        if (segment.value <= 0) {
                          return null;
                        }
                        const barHeight = Math.max(2, (segment.value / peak) * innerHeight);
                        const y = cursor - barHeight;
                        cursor = y;
                        const swatchClass =
                          series.find((entry) => entry.key === segment.key)?.swatchClass ?? "";
                        return (
                          <rect
                            className={`${swatchClass}${form === "cancelled" ? " is-cancelled-bar" : ""}`}
                            height={Math.max(1, barHeight - 1)}
                            key={segment.key}
                            pointerEvents="none"
                            rx={3}
                            width={GEOMETRY.bar}
                            x={barX}
                            y={y}
                          />
                        );
                      })}
                      {total === 0 ? (
                        <rect
                          className={series[0]?.swatchClass ?? ""}
                          height={2}
                          pointerEvents="none"
                          rx={1}
                          width={GEOMETRY.bar}
                          x={barX}
                          y={baseline - 2}
                        />
                      ) : null}
                      {form === "failed" ? (
                        <rect
                          className="observability-axis-frame is-failed"
                          fill={`url(#${failedPatternId})`}
                          height={totalBarHeight}
                          pointerEvents="none"
                          rx={3}
                          width={GEOMETRY.bar}
                          x={barX}
                          y={barTop}
                        />
                      ) : null}
                      {form === "cancelled" ? (
                        <rect
                          className="observability-axis-frame is-cancelled"
                          fill="none"
                          height={totalBarHeight}
                          pointerEvents="none"
                          rx={3}
                          width={GEOMETRY.bar}
                          x={barX}
                          y={barTop}
                        />
                      ) : null}
                      {form === "running" ? (
                        <rect
                          className="observability-axis-frame is-running"
                          fill={`url(#${runningPatternId})`}
                          height={totalBarHeight}
                          pointerEvents="none"
                          rx={3}
                          width={GEOMETRY.bar}
                          x={barX}
                          y={barTop}
                        />
                      ) : null}
                    </>
                  )}

                  <StatusGlyph form={form} cx={centre} cy={baseline + 12} />

                  <text
                    className={`observability-axis-step${focused ? " is-focused" : ""}`}
                    pointerEvents="none"
                    textAnchor="middle"
                    x={centre}
                    y={GEOMETRY.height - 6}
                  >
                    {item.shortLabel}
                  </text>
                </g>
              );
            })}
          </svg>
        </div>
      )}

      <div className="observability-axis-readout" aria-live="polite">
        {activeItem === null ? (
          <Text as="p" role="metadata">
            {t("observability.executionAxis.readoutPrompt")}
          </Text>
        ) : (
          <Cluster gap="normal" align="baseline" className="perdura-text-metadata observability-axis-readout-row">
            <strong>{activeItem.label}</strong>
            <span className={`observability-axis-status is-${statusFormOf(activeItem.status)}`}>
              {t(STATUS_LABEL_KEY[activeItem.status])}
            </span>
            <span>
              {t("observability.executionAxis.readoutContext", {
                input: fmtTokenOrUnknown(activeItem.inputTokens),
                cached: fmtTokenOrUnknown(activeItem.cachedInputTokens),
              })}
            </span>
            <span>
              {t("observability.executionAxis.readoutOutput", {
                output: fmtTokenOrUnknown(activeItem.outputTokens),
              })}
            </span>
            <span>
              {t("observability.executionAxis.readoutModel", {
                duration: fmtDurationMs(activeItem.modelMs),
              })}
            </span>
            <span>
              {t("observability.executionAxis.readoutCode", {
                duration: fmtDurationMs(activeItem.codeMs),
              })}
            </span>
            {activeItem.detailNote ? <span>{activeItem.detailNote}</span> : null}
            {activeItem.error ? <span className="is-danger">{activeItem.error}</span> : null}
          </Cluster>
        )}
      </div>

      <Row align="center" justify="space-between" gap="normal" className="observability-axis-footer">
        <Text as="p" role="supporting" className="observability-axis-note">
          {t("observability.executionAxis.gapNote")}
        </Text>
        {totalCount !== undefined && totalCount > items.length ? (
          <Inline align="center" gap="normal" className="observability-axis-paging">
            <Text role="metadata">
              {t("observability.executionAxis.showingCount", {
                shown: fmtNum(items.length),
                total: fmtNum(totalCount),
              })}
            </Text>
            {hasMore && onLoadMore !== undefined ? (
              <Button
                variant="secondary"
                size="sm"
                disabled={loadingMore}
                onClick={onLoadMore}
              >
                {t(
                  loadingMore
                    ? "observability.executionAxis.loadingMore"
                    : "observability.executionAxis.loadMore",
                )}
              </Button>
            ) : null}
          </Inline>
        ) : null}
      </Row>
    </Grid>
  );
}

/** Server-computed totals matching UsagePanel and `perdura observe`; never summed in the browser. */
export function ExecutionTotals({
  usage,
  modelMs,
  codeMs,
}: {
  usage: UsageTotalsViewOutput;
  modelMs: number | null | undefined;
  codeMs: number | null | undefined;
}) {
  const allUnmeasured =
    usage.model_call_count > 0 && usage.unmeasured_call_count === usage.model_call_count;
  const spent = shownCost(usage);
  const costDetail = [
    t("observability.usage.costDetail", { calls: fmtNum(usage.model_call_count) }),
    spent.excluded,
  ]
    .filter((part) => part !== undefined)
    .join(" · ");

  return (
    <Grid columns="implicit" gap="0" className="metric-grid observability-totals-grid">
      <Metric
        label={t("observability.runDetail.inputTokensLabel")}
        value={allUnmeasured ? UNKNOWN_VALUE : fmtTokens(usage.input_tokens)}
        detail={
          allUnmeasured
            ? undefined
            : t("observability.usage.inputDetail", {
                uncached: fmtTokens(usage.uncached_input_tokens),
                writes: fmtTokens(usage.cache_write_input_tokens),
              })
        }
      />
      <Metric
        label={t("observability.runDetail.cachedTokensLabel")}
        value={allUnmeasured ? UNKNOWN_VALUE : fmtTokens(usage.cached_input_tokens)}
        detail={
          allUnmeasured
            ? undefined
            : `${fmtPercent(usage.cache_hit_rate)} · ${t("observability.runDetail.cacheWriteDetail", {
                writes: fmtTokens(usage.cache_write_input_tokens),
              })}`
        }
      />
      <Metric
        label={t("observability.runDetail.outputTokensLabel")}
        value={allUnmeasured ? UNKNOWN_VALUE : fmtTokens(usage.output_tokens)}
      />
      <Metric
        label={t("observability.runDetail.costLabel")}
        value={spent.cost}
        secondLine={spent.subscription}
        detail={costDetail}
      />
      <Metric
        label={t("observability.runDetail.modelTimeLabel")}
        value={fmtDurationMs(modelMs)}
      />
      <Metric
        label={t("observability.runDetail.codeTimeLabel")}
        value={fmtDurationMs(codeMs)}
      />
    </Grid>
  );
}
