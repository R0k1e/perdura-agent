import { describe, expect, it } from "vitest";
import type { DashboardRuntimeAccountUsageView } from "@/generated/ui/schemas";
import { accountUsageWindowViews } from "@/infra/platform/accountUsagePresentation";

function buildAccountUsage(
  windows: DashboardRuntimeAccountUsageView["windows"],
): DashboardRuntimeAccountUsageView {
  return {
    model_name: "codex",
    provider: "openai-codex",
    supported: true,
    access_mode: "local_subscription",
    access_ready: true,
    title: "Account limits",
    plan: "Pro",
    lines: [],
    windows,
    error: null,
  };
}

describe("accountUsageWindowViews", () => {
  it("projects every structured window as remaining capacity", () => {
    const rows = accountUsageWindowViews(buildAccountUsage([
      { label: "Session", used_percent: 37.6, reset_at: null, detail: "Later" },
      { label: "Weekly", used_percent: 100, reset_at: null, detail: null },
      { label: "Weekly (Opus)", used_percent: null, reset_at: null, detail: null },
    ]));
    expect(rows.map(row => row.remainingPercent)).toEqual([62, 0, null]);
    expect(rows.map(row => row.usedPercent)).toEqual([38, 100, null]);
    expect(rows[0]?.resetDetail).toBe("Later");
  });
  it("keeps an empty response empty", () => {
    expect(accountUsageWindowViews(buildAccountUsage([]))).toEqual([]);
  });
});
