import { describe, expect, it } from "vitest";
import { buildVerdict } from "./ObservabilityVerdict";
import type { DashboardAttentionListResponseOutput, RuntimeStatsViewOutput } from "@/generated/ui/schemas";

function stats(degradationCode: RuntimeStatsViewOutput["process_boundary"]["degradation_code"]): RuntimeStatsViewOutput {
  return {
    contexts: { open: 0, closed: 0, total: 0 },
    process: {
      agents_rss_bytes: 0,
      cpu_percent: 0,
      pid: 1,
      rss_bytes: 0,
      system_total_bytes: 0,
      vms_bytes: 0,
    },
    process_boundary: {
      degradation_code: degradationCode,
      isolation_released: false,
      mode: "workspace-write",
      guarantees: [],
      kind: "seatbelt",
      file_enforcement: "strict",
    },
    code_runs: { running: 0, settled_today: 0, total: 0 },
    inferences: { running: 0, suspended: 0, total: 0 },
    storage: {
      state_bytes: { bytes: 0, sampled_at: "2026-08-10T09:00:00Z", unavailable_reason: null },
      cache_roots: [],
      shared_task_environment_bytes: { bytes: 0, sampled_at: "2026-08-10T09:00:00Z", unavailable_reason: null },
    },
    startup: { duration_ns: 0, phases: [] },
    timestamp: "2026-08-10T09:00:00Z",
    uptime_seconds: 10,
  };
}

type HealthItemStatus = "ok" | "warning" | "failed" | "unknown";

function health(
  items: readonly { id: string; status: HealthItemStatus; title: string }[],
) {
  return {
    profile: "quick" as const,
    status: "ok" as const,
    items: items.map((item) => ({
      code: null,
      guide: "",
      requires_sudo: false,
      id: item.id,
      message: "",
      status: item.status,
      title: item.title,
    })),
  };
}

const failingGroup: DashboardAttentionListResponseOutput[number] = {
  context_id: "context-7",
  inference_id: "run-3",
  kind: "operation_failure",
  severity: "error",
  subject: "file.show",
  summary: "no such file",
  superseded: false,
  occurrence_count: 2,
  first_occurred_at: 1,
  last_occurred_at: 2,
  latest_code_run_number: 3,
};

const warningGroup: DashboardAttentionListResponseOutput[number] = {
  ...failingGroup,
  kind: "diagnostic",
  severity: "warning",
  subject: "inference.retry",
  occurrence_count: 3,
};

describe("buildVerdict", () => {
  it("says nothing needs handling when nothing does", () => {
    const verdict = buildVerdict({
      attention: [],
      health: health([{ id: "db", status: "ok", title: "Domain log" }]),
      stats: stats(null),
    });
    expect(verdict.needsAttention).toBe(false);
    expect(verdict.targets).toEqual([]);
  });

  it("does not turn on a warning alone", () => {
    const verdict = buildVerdict({
      attention: [warningGroup],
      health: health([{ id: "db", status: "warning", title: "Storage headroom" }]),
      stats: stats(null),
    });
    expect(verdict.needsAttention).toBe(false);
    expect(verdict.warningGroupCount).toBe(1);
  });

  it("turns on a failed health check and names it", () => {
    const verdict = buildVerdict({
      attention: [],
      health: health([{ id: "provider", status: "failed", title: "Provider reachability" }]),
      stats: stats(null),
    });
    expect(verdict.needsAttention).toBe(true);
    expect(verdict.targets.map((target) => target.label)).toEqual([
      "Provider reachability",
    ]);
  });

  it("turns on a degraded process boundary", () => {
    const verdict = buildVerdict({
      attention: [],
      health: health([]),
      stats: stats("forced_managed_process"),
    });
    expect(verdict.needsAttention).toBe(true);
    expect(verdict.degradationCode).toBe("forced_managed_process");
  });

  it("names every failing group with the scope that opens it", () => {
    const verdict = buildVerdict({
      attention: [failingGroup, warningGroup],
      health: health([]),
      stats: stats(null),
    });
    expect(verdict.needsAttention).toBe(true);
    expect(verdict.errorGroupCount).toBe(1);
    expect(verdict.targets[0].selection).toEqual({
      contextId: "context-7",
      inferenceId: "run-3",
      codeRunId: null,
    });
  });

  it("states a group that named no Run and opens nothing", () => {
    const verdict = buildVerdict({
      attention: [{ ...failingGroup, context_id: null, inference_id: null, latest_code_run_number: null }],
      health: health([]),
      stats: stats(null),
    });
    expect(verdict.needsAttention).toBe(true);
    expect(verdict.targets[0].selection).toBeNull();
  });
});
