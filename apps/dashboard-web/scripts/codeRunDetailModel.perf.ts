import { expect, it } from "vitest";
import { filterCodeRunRows, codeRunListRows } from "../src/domains/workbench/codeRunDetailModel";

it("filters 5,000 CodeRuns within the Dashboard budget", () => {
  const codeRuns = Array.from({ length: 5000 }, (_, index) => ({
    status: "completed",
    tool_calls: [],
    unattributed_async_results: [],
    work_item_transitions: [],
    code_run_id: `s${index}`,
    context_id: "c",
    run_id: "r",
    number: index,
    admitted_at: 1,
    title: `summary ${index}`,
    input_tokens: 10,
    output_tokens: 5,
  }));
  const rows = codeRunListRows(codeRuns, null);
  const budget = Number(process.env.PERDURA_DASHBOARD_PERFORMANCE_BUDGET_MS);
  const started = performance.now();
  const matches = filterCodeRunRows(rows, "summary 4999", "all");
  const elapsed = performance.now() - started;
  process.stdout.write(`dashboard_codeRun_filter elapsed=${elapsed.toFixed(3)}ms limit=${budget}ms\n`);
  expect(matches.map((row) => row.codeRunId)).toEqual(["s4999"]);
  expect(elapsed).toBeLessThan(budget);
});
