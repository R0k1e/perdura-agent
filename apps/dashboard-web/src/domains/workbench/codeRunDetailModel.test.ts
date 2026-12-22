import { describe, expect, it } from "vitest";
import { recordedCodeRun, recordedOperation } from "@/__tests__/codeRunRecords";
import { codeRunIsWaiting, codeRunListRows, filterCodeRunRows } from "./codeRunDetailModel";

describe("codeRunIsWaiting", () => {
  const pending = recordedOperation({ operation_id: "a", outcome: null, certainty: "not_started" });
  it.each([
    ["succeeded", [pending], true],
    ["succeeded", [recordedOperation({ operation_id: "a" })], false],
    ["succeeded", [], false],
    ["running", [pending], false],
    ["failed", [pending], false],
  ] as const)("reads a %s CodeRun with %j as waiting: %s", (status, operations, waiting) => {
    expect(codeRunIsWaiting({ status, operations: [...operations] })).toBe(waiting);
  });
});

describe("CodeRun list rows", () => {
  const codeRun = (number: number) => recordedCodeRun({ code_run_id: `code-run-${number}`, number, title: `Read part ${number}`, status: number === 900 ? "failed" : "succeeded" });

  it("names and finds a CodeRun by the number every other surface shows", () => {
    const rows = codeRunListRows([recordedCodeRun({ number: 51 })]);
    expect(rows[0]?.number).toBe(52);
    expect(filterCodeRunRows(rows, "52", "all")).toHaveLength(1);
    expect(filterCodeRunRows(rows, "51", "all")).toHaveLength(0);
  });

  it("finds the matching CodeRun in a large Context", () => {
    const rows = codeRunListRows(Array.from({ length: 1_000 }, (_, number) => codeRun(number)));
    expect(filterCodeRunRows(rows, "part 900", "failed").map((row) => row.number)).toEqual([901]);
    expect(filterCodeRunRows(rows, "", "failed")).toHaveLength(1);
  });

  it("counts the tokens of the model call that submitted it, and none when no call did", () => {
    expect(codeRunListRows([codeRun(1), recordedCodeRun({ origin: "subscription", inference_id: null, usage: null })]).map((row) => row.tokens)).toEqual([18400, 0]);
  });
});
