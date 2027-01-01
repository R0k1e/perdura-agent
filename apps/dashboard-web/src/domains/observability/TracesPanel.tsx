import { Grid, Inline, Row } from "@/primitives/StyleUtilities";
import { Database, TreeStructure } from "@phosphor-icons/react";
import { useState } from "react";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { shortId } from "@/infra/shortId";
import { ErrorPanel, PanelBody, fmtNum } from "./SystemViewPrimitives";
import { useTraceDetailQuery, useTracesQuery } from "./observabilityQueries";
import type { SpanRecordOutput, TraceSummaryOutput } from "@/generated/ui/schemas";

const ERROR_STATUS = "ERROR";

export type WaterfallRow = {
  span: SpanRecordOutput;
  depth: number;
  offsetRatio: number;
  widthRatio: number;
};

// Lay spans out as a waterfall: depth comes from the parent chain, and the bar
// geometry is each span's position inside the trace window. A span whose parent
// is missing (retention pruned it) is treated as a root so nothing disappears.
export function buildWaterfall(
  spans: readonly SpanRecordOutput[],
): WaterfallRow[] {
  if (spans.length === 0) {
    return [];
  }
  const byId = new Map(spans.map((span) => [span.span_id, span]));
  const traceStart = Math.min(...spans.map((span) => span.start_ns));
  const traceEnd = Math.max(...spans.map((span) => span.end_ns));
  const window = Math.max(1, traceEnd - traceStart);
  const depthOf = (span: SpanRecordOutput): number => {
    let depth = 0;
    let cursor = span.parent_span_id;
    const guard = new Set<string>([span.span_id]);
    while (cursor !== null && byId.has(cursor) && !guard.has(cursor)) {
      guard.add(cursor);
      depth += 1;
      cursor = byId.get(cursor)?.parent_span_id ?? null;
    }
    return depth;
  };
  return [...spans]
    .sort((left, right) => left.start_ns - right.start_ns)
    .map((span) => ({
      span,
      depth: depthOf(span),
      offsetRatio: (span.start_ns - traceStart) / window,
      widthRatio: Math.max(0.005, span.duration_ns / window),
    }));
}

export function formatDuration(durationNs: number): string {
  const ms = durationNs / 1_000_000;
  if (ms >= 1000) {
    return t("observability.runtime.duration.seconds", { value: (ms / 1000).toFixed(2) });
  }
  if (ms >= 1) {
    return t("observability.runtime.duration.milliseconds", { value: ms.toFixed(1) });
  }
  return t("observability.runtime.duration.microseconds", { value: Math.max(0, Math.round(durationNs / 1000)) });
}

function TraceWaterfall({ spans }: { spans: readonly SpanRecordOutput[] }) {
  const rows = buildWaterfall(spans);
  return (
    <Grid as="ol" columns="single" gap="tight" className="trace-waterfall">
      {rows.map(({ span, depth, offsetRatio, widthRatio }) => (
        <Grid as="li" align="center" columns="implicit" gap="normal"
          className={`trace-span${span.status_code === ERROR_STATUS ? " is-error" : ""}`}
          key={span.span_id}
        >
          <span className="trace-span-name" style={{ paddingLeft: `${depth * 14}px` }}>
            {span.name}
          </span>
          <span className="trace-span-track">
            <span
              className="trace-span-bar"
              style={{
                marginInlineStart: `${offsetRatio * 100}%`,
                inlineSize: `${widthRatio * 100}%`,
              }}
            />
          </span>
          <code>{formatDuration(span.duration_ns)}</code>
        </Grid>
      ))}
    </Grid>
  );
}

function TraceRow({
  trace,
  expanded,
  onToggle,
}: {
  trace: TraceSummaryOutput;
  expanded: boolean;
  onToggle: (traceId: string) => void;
}) {
  const detail = useTraceDetailQuery(expanded ? trace.trace_id : null);
  return (
    <div>
      <Row as={Button} align="center" gap="normal"
        aria-expanded={expanded}
        className={`quiet-row trace-row${trace.status === ERROR_STATUS ? " is-error" : ""}`}
        onClick={() => onToggle(trace.trace_id)}
        variant="row"
      >
        <span>
          {trace.inference_id === null ? trace.root_name : t("observability.tracesPanel.rowLabel", {
            name: trace.root_name,
            run: shortId(trace.inference_id),
          })}
        </span>
        <code>
          {t("observability.tracesPanel.rowValue", {
            duration: formatDuration(trace.duration_ns),
            spans: fmtNum(trace.span_count),
          })}
        </code>
      </Row>
      {!expanded ? null : detail.status === "pending" ? (
        <LoadingIndicator
          layout="block"
          label={t("observability.tracesPanel.loadingSpans")}
        />
      ) : detail.status === "error" ? (
        <><ErrorPanel failure={detail.error} /><Button onClick={() => { void detail.refetch(); }}>{t("observability.verdict.refresh")}</Button></>
      ) : detail.data.length === 0 ? (
        <SurfaceEmptyState
          body={t("observability.tracesPanel.spansEmptyDetail")}
          icon={<Database aria-hidden="true" size={20} />}
          title={t("observability.tracesPanel.spansEmptyTitle")}
        />
      ) : (
        <TraceWaterfall spans={detail.data} />
      )}
    </div>
  );
}

// A trace explorer is a debugger, not a health signal: it opens when the reader
// has already decided to look at one.
export function TracesPanel({ scope }: { scope: { contextId: string | null; inferenceId: string | null } }) {
  const query = useTracesQuery(scope);
  const [expanded, setExpanded] = useState<string | null>(null);

  return (
    <DisclosurePanel
      className="observability-panel-surface"
      summary={
        <Inline as="span" align="baseline" gap="normal" wrap="wrap" className="observability-disclosure-summary">
          <TreeStructure size={16} />
          <strong>{t("observability.tracesPanel.title")}</strong>
          <small>
            {query.data === undefined
              ? ""
              : t("observability.tracesPanel.summaryNote", {
                  traces: fmtNum(query.data.length),
                })}
          </small>
        </Inline>
      }
    >
      <PanelBody query={query}>
        {(traces) =>
          traces.length === 0 ? (
            <SurfaceEmptyState
              body={t("observability.tracesPanel.emptyDetail")}
              icon={<Database aria-hidden="true" size={20} />}
              title={t("observability.tracesPanel.emptyTitle")}
            />
          ) : (
            <Grid columns="single" gap="normal">
              {traces.map((trace) => (
                <TraceRow
                  expanded={expanded === trace.trace_id}
                  key={trace.trace_id}
                  onToggle={(traceId) =>
                    setExpanded((current) => (current === traceId ? null : traceId))
                  }
                  trace={trace}
                />
              ))}
            </Grid>
          )
        }
      </PanelBody>
    </DisclosurePanel>
  );
}
