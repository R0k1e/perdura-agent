import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { TracesPanel, buildWaterfall, formatDuration } from "./TracesPanel";
import type { SpanRecordOutput } from "@/generated/ui/schemas";

const observations = vi.hoisted(() => [{
  trace_id: "host-trace", root_name: "host.start", context_id: null, inference_id: null,
  start_ns: 0, duration_ns: 1_000_000, span_count: 1, status: "UNSET",
}]);
vi.mock("./observabilityQueries", () => ({
  useTracesQuery: () => ({ status: "success", data: observations }),
  useTraceDetailQuery: () => ({ status: "success", data: [] }),
}));

it("renders a retained Host trace without inventing execution identity", () => {
  const markup = renderToStaticMarkup(createElement(TracesPanel, {
    scope: { contextId: null, inferenceId: null },
  }));
  expect(markup).toContain(observations[0].root_name);
});

function span(
  overrides: Partial<SpanRecordOutput> & Pick<SpanRecordOutput, "span_id">,
): SpanRecordOutput {
  return {
    attributes: {},
    duration_ns: 1_000_000,
    end_ns: 1_000_000,
    context_id: "context-1",
    name: "span",
    parent_span_id: null,
    service_name: "perdura",
    start_ns: 0,
    status_code: "UNSET",
    status_message: "",
    inference_id: "run-1",
    trace_id: "trace-1",
    ...overrides,
  };
}

describe("buildWaterfall", () => {
  it("returns no rows for an empty trace", () => {
    expect(buildWaterfall([])).toEqual([]);
  });

  it("nests spans by their parent chain", () => {
    const rows = buildWaterfall([
      span({ span_id: "root", name: "code_run", start_ns: 0, end_ns: 4_000_000 }),
      span({
        span_id: "child",
        name: "llm.complete",
        parent_span_id: "root",
        start_ns: 1_000_000,
        end_ns: 2_000_000,
      }),
      span({
        span_id: "grandchild",
        name: "sandbox.syscall",
        parent_span_id: "child",
        start_ns: 1_200_000,
        end_ns: 1_800_000,
      }),
    ]);

    expect(rows.map((row) => [row.span.name, row.depth])).toEqual([
      ["code_run", 0],
      ["llm.complete", 1],
      ["sandbox.syscall", 2],
    ]);
  });

  it("orders rows by start time regardless of input order", () => {
    const rows = buildWaterfall([
      span({ span_id: "b", name: "second", start_ns: 5, end_ns: 10 }),
      span({ span_id: "a", name: "first", start_ns: 1, end_ns: 10 }),
    ]);

    expect(rows.map((row) => row.span.name)).toEqual(["first", "second"]);
  });

  it("places each bar at its offset and width inside the trace window", () => {
    const rows = buildWaterfall([
      span({ span_id: "root", start_ns: 0, end_ns: 10_000, duration_ns: 10_000 }),
      span({
        span_id: "half",
        parent_span_id: "root",
        start_ns: 5_000,
        end_ns: 10_000,
        duration_ns: 5_000,
      }),
    ]);

    expect(rows[1].offsetRatio).toBeCloseTo(0.5);
    expect(rows[1].widthRatio).toBeCloseTo(0.5);
  });

  it("treats a span whose parent was pruned as a root", () => {
    const rows = buildWaterfall([
      span({ span_id: "orphan", name: "orphan", parent_span_id: "missing" }),
    ]);

    expect(rows[0].depth).toBe(0);
  });

  it("does not loop forever on a cyclic parent chain", () => {
    const rows = buildWaterfall([
      span({ span_id: "a", parent_span_id: "b" }),
      span({ span_id: "b", parent_span_id: "a" }),
    ]);

    expect(rows).toHaveLength(2);
    expect(rows.every((row) => Number.isFinite(row.depth))).toBe(true);
  });

  it("keeps a zero-duration span visible", () => {
    const rows = buildWaterfall([
      span({ span_id: "root", start_ns: 0, end_ns: 1_000, duration_ns: 1_000 }),
      span({
        span_id: "instant",
        parent_span_id: "root",
        start_ns: 500,
        end_ns: 500,
        duration_ns: 0,
      }),
    ]);

    expect(rows[1].widthRatio).toBeGreaterThan(0);
  });
});

describe("formatDuration", () => {
  it("renders sub-millisecond spans in microseconds", () => {
    expect(formatDuration(12_000)).toBe("12µs");
  });

  it("renders millisecond spans in milliseconds", () => {
    expect(formatDuration(2_500_000)).toBe("2.5ms");
  });

  it("renders second-scale spans in seconds", () => {
    expect(formatDuration(3_400_000_000)).toBe("3.40s");
  });
});
