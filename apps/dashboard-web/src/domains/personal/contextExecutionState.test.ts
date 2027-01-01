import { expect, it } from "vitest";
import { receiverExecution } from "./contextExecutionState";
import type { DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";
const run = (inference_id: string, phase: DashboardInferenceSummaryViewOutput["phase"], settled_at: number | null): DashboardInferenceSummaryViewOutput => ({ context_id: "owner", inference_id, name: "Recorded execution", phase, admitted_at: 1, started_at: 1, settled_at, wait_reason: null, failure: null });

it.each(["waiting", "paused"] as const)("shows the latest recorded execution after an earlier %s stop", (phase) => {
  const historical = run("old", phase, 2);
  const latest = run("new", "succeeded", 3);
  expect(receiverExecution([historical], null)).toBe(historical);
  expect(receiverExecution([latest, historical], null)).toBe(latest);
  expect(receiverExecution([latest, historical], "old")).toBe(historical);
});

it("retains an exact selected execution and handles missing evidence", () => {
  const latest = run("new", "running", null);
  expect(receiverExecution([latest], null)).toBe(latest);
  expect(receiverExecution([latest], "new")).toBe(latest);
  expect(receiverExecution([latest], "missing")).toBeNull();
  expect(receiverExecution([], null)).toBeNull();
});
