import { expect, it } from "vitest";
import { filterStepRows, stepListRows } from "../src/domains/workbench/stepDetailModel";

it("filters 5,000 Steps within the Dashboard budget", () => {
  const steps = Array.from({ length: 5000 }, (_, index) => ({
    status: "completed",
    tool_calls: [],
    unattributed_async_results: [],
    work_item_transitions: [],
    step_id: `s${index}`,
    context_id: "c",
    run_id: "r",
    step_seq: index,
    admitted_at: 1,
    agent_summary: `summary ${index}`,
    input_tokens: 10,
    output_tokens: 5,
  }));
  const rows = stepListRows(steps, null);
  const budget = Number(process.env.PERDURA_DASHBOARD_PERFORMANCE_BUDGET_MS);
  const started = performance.now();
  const matches = filterStepRows(rows, "summary 4999", "all");
  const elapsed = performance.now() - started;
  process.stdout.write(`dashboard_step_filter elapsed=${elapsed.toFixed(3)}ms limit=${budget}ms\n`);
  expect(matches.map((row) => row.stepId)).toEqual(["s4999"]);
  expect(elapsed).toBeLessThan(budget);
});
