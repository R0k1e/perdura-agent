import { Cluster, Grid, Inline, Row, Stack, Text } from "@/primitives/StyleUtilities";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { tooltip } from "@/primitives/tooltip";
import { fmtNum, fmtTokens } from "./SystemViewPrimitives";
import type { RunObservabilityViewOutput } from "@/generated/ui/schemas";
import { stepNumber } from "@/infra/stepNumber";

type ObservedStep = RunObservabilityViewOutput["steps"][number];

export enum StepChannel {
  TOKENS = "tokens",
  CONTEXT = "context",
  DURATION = "duration",
}

export enum StepMarker {
  PREFIX_CHANGED = "prefix_changed",
  CACHE_MISSED = "cache_missed",
  TOOL_FAILED = "tool_failed",
  STEP_FAILED = "step_failed",
  DIAGNOSED = "diagnosed",
}

export type ChannelSeries = {
  readonly key: string;
  readonly labelKey: TranslationKey;
  // The ramp step is named rather than composed, so the one place a class name
  // exists is the one place style reachability can see it.
  readonly swatchClass: string;
};

export type AxisColumn = {
  readonly stepId: string;
  readonly stepIdx: number;
  readonly terminal: string;
  // Absent, not zero: a Step whose measurement was never recorded leaves a gap.
  readonly segments: readonly { readonly key: string; readonly value: number }[] | null;
  readonly total: number | null;
  readonly markers: readonly StepMarker[];
};

const CHANNEL_SERIES: Record<StepChannel, readonly ChannelSeries[]> = {
  [StepChannel.TOKENS]: [
    { key: "cached", labelKey: "observability.stepAxis.series.cachedInput", swatchClass: "ramp-tokens-1" },
    { key: "uncached", labelKey: "observability.stepAxis.series.uncachedInput", swatchClass: "ramp-tokens-2" },
    { key: "output", labelKey: "observability.stepAxis.series.output", swatchClass: "ramp-tokens-3" },
  ],
  [StepChannel.CONTEXT]: [
    { key: "static_prompt", labelKey: "observability.stepAxis.series.staticPrompt", swatchClass: "ramp-context-1" },
    { key: "data_plane", labelKey: "observability.stepAxis.series.dataPlane", swatchClass: "ramp-context-2" },
    { key: "retained_history", labelKey: "observability.stepAxis.series.retainedHistory", swatchClass: "ramp-context-3" },
    { key: "current_mailbox", labelKey: "observability.stepAxis.series.mailbox", swatchClass: "ramp-context-4" },
    { key: "provider_messages", labelKey: "observability.stepAxis.series.providerMessages", swatchClass: "ramp-context-5" },
  ],
  [StepChannel.DURATION]: [
    { key: "prepare", labelKey: "observability.stepAxis.series.prepare", swatchClass: "ramp-duration-1" },
    { key: "inference", labelKey: "observability.stepAxis.series.inference", swatchClass: "ramp-duration-2" },
    { key: "execution", labelKey: "observability.stepAxis.series.execution", swatchClass: "ramp-duration-3" },
    { key: "decision", labelKey: "observability.stepAxis.series.decision", swatchClass: "ramp-duration-4" },
  ],
};

function channelSeries(channel: StepChannel): readonly ChannelSeries[] {
  return CHANNEL_SERIES[channel];
}

function tokenSegments(step: ObservedStep): AxisColumn["segments"] {
  if (step.usage === null) {
    return null;
  }
  return [
    { key: "cached", value: step.usage.cached_input_tokens },
    { key: "uncached", value: step.usage.uncached_input_tokens },
    { key: "output", value: step.usage.output_tokens },
  ];
}

function contextSegments(step: ObservedStep): AxisColumn["segments"] {
  if (step.context === null) {
    return null;
  }
  return [
    { key: "static_prompt", value: step.context.static_prompt.current.characters },
    { key: "data_plane", value: step.context.data_plane.current.characters },
    { key: "retained_history", value: step.context.retained_history.current.characters },
    { key: "current_mailbox", value: step.context.current_mailbox.current.characters },
    { key: "provider_messages", value: step.context.provider_messages.current.characters },
  ];
}

function durationSegments(step: ObservedStep): AxisColumn["segments"] {
  const parts = [
    { key: "prepare", value: step.timing.prepare_ms },
    { key: "inference", value: step.timing.inference_ms },
    { key: "execution", value: step.timing.execution_ms },
    { key: "decision", value: step.timing.decision_ms },
  ].filter((part) => part.value !== null && part.value !== undefined);
  if (parts.length === 0) {
    return null;
  }
  return parts.map((part) => ({ key: part.key, value: part.value ?? 0 }));
}

function segmentsFor(step: ObservedStep, channel: StepChannel): AxisColumn["segments"] {
  if (channel === StepChannel.TOKENS) return tokenSegments(step);
  if (channel === StepChannel.CONTEXT) return contextSegments(step);
  return durationSegments(step);
}

function markersFor(step: ObservedStep, previous: ObservedStep | undefined): StepMarker[] {
  const markers: StepMarker[] = [];
  const fingerprint = step.usage?.stable_prefix_fingerprint;
  const previousFingerprint = previous?.usage?.stable_prefix_fingerprint;
  // The first recorded fingerprint of a Run has no predecessor to differ
  // from, so it is never reported as a change.
  if (
    fingerprint !== undefined &&
    previousFingerprint !== undefined &&
    fingerprint !== previousFingerprint
  ) {
    markers.push(StepMarker.PREFIX_CHANGED);
  }
  if (step.usage !== null && !step.usage.realized_cache_hit) {
    markers.push(StepMarker.CACHE_MISSED);
  }
  if (step.tools.failed_count > 0) {
    markers.push(StepMarker.TOOL_FAILED);
  }
  if (step.terminal.kind === "failed" || step.terminal.kind === "error") {
    markers.push(StepMarker.STEP_FAILED);
  }
  if (step.diagnostics.length > 0) {
    markers.push(StepMarker.DIAGNOSED);
  }
  return markers;
}

export function buildStepAxis(
  steps: readonly ObservedStep[],
  channel: StepChannel,
): AxisColumn[] {
  return steps.map((step, index) => {
    const segments = segmentsFor(step, channel);
    return {
      stepId: step.step_id,
      stepIdx: step.step_seq,
      terminal: step.terminal.kind ?? "running",
      segments,
      total:
        segments === null
          ? null
          : segments.reduce((sum, segment) => sum + segment.value, 0),
      markers: markersFor(step, index === 0 ? undefined : steps[index - 1]),
    };
  });
}

const GEOMETRY = {
  left: 56,
  right: 16,
  top: 16,
  bottom: 22,
  height: 190,
  column: 74,
  bar: 34,
};

const MARKER_GLYPH: Record<StepMarker, string> = {
  [StepMarker.PREFIX_CHANGED]: "P",
  [StepMarker.CACHE_MISSED]: "C",
  [StepMarker.TOOL_FAILED]: "T",
  [StepMarker.STEP_FAILED]: "S",
  [StepMarker.DIAGNOSED]: "D",
};

const MARKER_SEVERITY: Record<StepMarker, "warning" | "error"> = {
  [StepMarker.PREFIX_CHANGED]: "warning",
  [StepMarker.CACHE_MISSED]: "warning",
  [StepMarker.TOOL_FAILED]: "error",
  [StepMarker.STEP_FAILED]: "error",
  [StepMarker.DIAGNOSED]: "warning",
};

function formatValue(channel: StepChannel, value: number): string {
  if (channel === StepChannel.DURATION) {
    return t("observability.stepAxis.milliseconds", { value: fmtNum(value) });
  }
  return fmtTokens(value);
}

function formatSigned(value: number): string {
  return value > 0 ? `+${fmtNum(value)}` : fmtNum(value);
}

function formatTextSize(
  label: string,
  size: { current: { characters: number }; character_delta: number },
): string {
  return t("observability.stepAxis.detail.textSize", {
    current: fmtNum(size.current.characters),
    delta: formatSigned(size.character_delta),
    label,
  });
}

function axisTooltip(
  step: ObservedStep,
  column: AxisColumn,
  channel: StepChannel,
): string {
  const lines = [
    t("observability.stepAxis.detail.step", { step: stepNumber(step.step_seq) }),
    t("observability.stepAxis.detail.terminal", {
      terminal: column.terminal,
    }),
    t("observability.stepAxis.detail.total", {
      value:
        column.total === null
          ? t("observability.stepAxis.notRecorded")
          : formatValue(channel, column.total),
    }),
  ];
  if (channel === StepChannel.CONTEXT && step.context !== null) {
    const contextSizes = [
      ["static_prompt", step.context.static_prompt],
      ["data_plane", step.context.data_plane],
      ["retained_history", step.context.retained_history],
      ["current_mailbox", step.context.current_mailbox],
      ["provider_messages", step.context.provider_messages],
    ] as const;
    for (const [key, size] of contextSizes) {
      const series = CHANNEL_SERIES[StepChannel.CONTEXT].find(
        (entry) => entry.key === key,
      );
      if (series !== undefined) {
        lines.push(formatTextSize(t(series.labelKey), size));
      }
    }
  }
  if (channel === StepChannel.TOKENS && step.usage !== null) {
    lines.push(
      t("observability.stepAxis.detail.tokenBreakdown", {
        cached: fmtTokens(step.usage.cached_input_tokens),
        input: fmtTokens(step.usage.input_tokens),
        output: fmtTokens(step.usage.output_tokens),
        uncached: fmtTokens(step.usage.uncached_input_tokens),
      }),
    );
    lines.push(
      t("observability.stepAxis.detail.cache", {
        status: step.usage.realized_cache_hit
          ? t("observability.stepTable.cacheHit")
          : t("observability.stepTable.cacheMiss"),
      }),
    );
  }
  if (channel === StepChannel.DURATION && column.segments !== null) {
    lines.push(
      t("observability.stepAxis.detail.durationBreakdown", {
        value: column.segments
          .map((segment) => `${segment.key} ${formatValue(channel, segment.value)}`)
          .join(" · "),
      }),
    );
  }
  if (step.tools.failed_count > 0) {
    lines.push(
      t("observability.stepAxis.detail.failedTools", {
        count: fmtNum(step.tools.failed_count),
      }),
    );
  }
  if (step.terminal.error_summary) {
    lines.push(
      t("observability.stepAxis.detail.failure", {
        detail: [
          step.terminal.error_category,
          step.terminal.error_summary,
          step.terminal.error_location,
        ]
          .filter((value): value is string => value !== null && value !== undefined)
          .join(" · "),
      }),
    );
  }
  if (column.markers.length > 0) {
    lines.push(
      t("observability.stepAxis.detail.markers", {
        markers: column.markers.map((marker) => t(MARKER_LABEL_KEY[marker])).join(" · "),
      }),
    );
  }
  return lines.join("\n");
}

const CHANNEL_LABEL_KEY: Record<StepChannel, TranslationKey> = {
  [StepChannel.TOKENS]: "observability.stepAxis.channel.tokens",
  [StepChannel.CONTEXT]: "observability.stepAxis.channel.context",
  [StepChannel.DURATION]: "observability.stepAxis.channel.duration",
};

const MARKER_LABEL_KEY: Record<StepMarker, TranslationKey> = {
  [StepMarker.PREFIX_CHANGED]: "observability.stepAxis.marker.prefixChanged",
  [StepMarker.CACHE_MISSED]: "observability.stepAxis.marker.cacheMissed",
  [StepMarker.TOOL_FAILED]: "observability.stepAxis.marker.toolFailed",
  [StepMarker.STEP_FAILED]: "observability.stepAxis.marker.stepFailed",
  [StepMarker.DIAGNOSED]: "observability.stepAxis.marker.diagnosed",
};

export function RunStepAxis({
  steps,
  channel,
  focusedStepIdx,
  onSelectChannel,
  onSelectStep,
}: {
  steps: readonly ObservedStep[];
  channel: StepChannel;
  focusedStepIdx: number | null;
  onSelectChannel: (channel: StepChannel) => void;
  onSelectStep: (stepIdx: number) => void;
}) {
  const columns = buildStepAxis(steps, channel);
  const series = channelSeries(channel);
  const width = GEOMETRY.left + GEOMETRY.right + columns.length * GEOMETRY.column;
  const innerHeight = GEOMETRY.height - GEOMETRY.top - GEOMETRY.bottom;
  const peak = Math.max(1, ...columns.map((column) => column.total ?? 0));
  const centreOf = (index: number) =>
    GEOMETRY.left + index * GEOMETRY.column + GEOMETRY.column / 2;

  return (
    <Grid columns="single" className="observability-axis">
      <Cluster justify="space-between" gap="normal">
        <Inline gap="tight" className="observability-channel-switch" role="group" aria-label={t("observability.stepAxis.channelAriaLabel")}>
          {Object.values(StepChannel).map((option) => (
            <Button
              aria-pressed={option === channel}
              key={option}
              onClick={() => onSelectChannel(option)}
              variant="row"
            >
              {t(CHANNEL_LABEL_KEY[option])}
            </Button>
          ))}
        </Inline>
        <Row align="center" gap="normal" className="perdura-text-metadata observability-axis-legend">
          {series.map((entry) => (
            <span key={entry.key}>
              <i className={entry.swatchClass} />
              {t(entry.labelKey)}
            </span>
          ))}
        </Row>
      </Cluster>
      {columns.length === 0 ? (
        <Text as="p" role="supporting" className="observability-empty-note">{t("observability.stepAxis.noSteps")}</Text>
      ) : (
        <div className="observability-axis-scroll">
          <svg
            aria-label={t("observability.stepAxis.chartAriaLabel", {
              channel: t(CHANNEL_LABEL_KEY[channel]),
            })}
            className="observability-axis-svg"
            height={GEOMETRY.height}
            role="img"
            viewBox={`0 0 ${width} ${GEOMETRY.height}`}
            width={width}
          >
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
                  {formatValue(channel, Math.round(peak * (1 - ratio)))}
                </text>
              </g>
            ))}
            {columns.map((column, index) => {
              const centre = centreOf(index);
              const step = steps[index];
              if (step === undefined) {
                return null;
              }
              const focused = focusedStepIdx === column.stepIdx;
              const detail = axisTooltip(step, column, channel);
              let cursor = GEOMETRY.top + innerHeight;
              return (
                <g key={column.stepId}>
                  <rect
                    className={`observability-axis-band${focused ? " is-focused" : ""}`}
                    height={innerHeight + 12}
                    onClick={() => onSelectStep(column.stepIdx)}
                    onKeyDown={(event) => {
                      if (event.key !== "Enter" && event.key !== " ") {
                        return;
                      }
                      event.preventDefault();
                      onSelectStep(column.stepIdx);
                    }}
                    rx={6}
                    role="button"
                    tabIndex={0}
                    width={GEOMETRY.column - 4}
                    x={GEOMETRY.left + index * GEOMETRY.column + 2}
                    y={GEOMETRY.top - 8}
                    {...tooltip(detail, "top")}
                  >
                  </rect>
                  {column.segments === null ? (
                    <text
                      className="observability-axis-gap"
                      pointerEvents="none"
                      textAnchor="middle"
                      x={centre}
                      y={GEOMETRY.top + innerHeight - 6}
                    >
                      {t("observability.stepAxis.notRecorded")}
                    </text>
                  ) : (
                    column.segments.map((segment) => {
                      if (segment.value <= 0) {
                        return null;
                      }
                      const barHeight = (segment.value / peak) * innerHeight;
                      const y = cursor - barHeight;
                      cursor = y;
                      const swatchClass =
                        series.find((entry) => entry.key === segment.key)?.swatchClass ??
                        "";
                      return (
                        <rect
                          className={swatchClass}
                          height={Math.max(1, barHeight - 2)}
                          key={segment.key}
                          rx={3}
                          pointerEvents="none"
                          width={GEOMETRY.bar}
                          x={centre - GEOMETRY.bar / 2}
                          y={y}
                        />
                      );
                    })
                  )}
                  <text
                    className={`observability-axis-step${focused ? " is-focused" : ""}`}
                    pointerEvents="none"
                    textAnchor="middle"
                    x={centre}
                    y={GEOMETRY.height - 6}
                  >
                    {stepNumber(column.stepIdx)}
                  </text>
                </g>
              );
            })}
          </svg>
          <Grid columns="single" gap="0"
            className="observability-marker-lane"
            style={{
              gridTemplateColumns: `${GEOMETRY.left}px repeat(${columns.length}, ${GEOMETRY.column}px)`,
              inlineSize: `${width}px`,
            }}
          >
            <div />
            {columns.map((column) => (
              <Stack gap="tight" className="observability-marker-cell" key={column.stepId}>
                {column.markers.map((marker) => (
                  <Grid as="span" columns="implicit"
                    className={`perdura-text-label perdura-text-semibold ${`observability-marker is-${MARKER_SEVERITY[marker]}`}`}
                    key={marker}
                    {...tooltip(
                      t("observability.stepAxis.detail.marker", {
                        marker: t(MARKER_LABEL_KEY[marker]),
                        step: stepNumber(column.stepIdx),
                      }),
                      "top",
                    )}
                  >
                    {MARKER_GLYPH[marker]}
                  </Grid>
                ))}
              </Stack>
            ))}
          </Grid>
        </div>
      )}
      <Text as="p" role="supporting" className="observability-axis-note">{t("observability.stepAxis.gapNote")}</Text>
    </Grid>
  );
}
