import { describe, expect, it } from "vitest";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { filterStepRows, stepIsWaiting, stepListRows, stepWakeReason } from "./stepDetailModel";

const base = { status: "completed", tool_calls: [], unattributed_async_results: [], work_item_transitions: [] };

describe("stepIsWaiting", () => {
  it.each([
    ["a registered wait", { ...base, work_item_transitions: [{ transition: "wait_registered" }] }, false, true],
    ["a call still unanswered", { ...base, tool_calls: [{ async_results: [{ outcome: null }] }] }, false, true],
    ["a syscall still unanswered", { ...base, unattributed_async_results: [{ outcome: null }] }, false, true],
    ["its Run resting after it", base, true, true],
    ["a settled async result", { ...base, tool_calls: [{ async_results: [{ outcome: "succeeded" }] }] }, false, false],
    ["nothing outstanding", base, false, false],
    ["a failure, which reads as failed", { ...base, status: "failed", work_item_transitions: [{ transition: "wait_registered" }] }, true, false],
  ])("%s", (_name, step, resting, expected) => {
    expect(stepIsWaiting(step as never, resting)).toBe(expected);
  });
});

describe("stepWakeReason", () => {
  it("names what woke a Step from its first category, or its entry when no input woke it", () => {
    setLocale(Locale.EN);
    expect(stepWakeReason({ categories: ["event", "im"], inputs: [] })).toBe(t("workbench.stepDialog.wakeTemplate", { reason: t("workbench.stepDialog.wakeEvent") }));
    expect(stepWakeReason({ categories: [], inputs: [], entry_state: "initial" })).toBe(t("workbench.stepDialog.wakeTemplate", { reason: t("workbench.stepDialog.wakeTaskStart") }));
  });
  it("reads the Runtime's step report as the previous Step coming back", () => {
    setLocale(Locale.EN);
    expect(stepWakeReason({ categories: ["system"], inputs: [{ message_id: "m", category: "system", sender: "system", preview: "External event 'step.report' resumed this Run." }] })).toBe(t("workbench.stepDialog.wakeTemplate", { reason: t("workbench.stepDialog.wakePreviousStep") }));
  });
  it("has no reason where the recording has none", () => {
    expect(stepWakeReason(null)).toBeNull();
    expect(stepWakeReason({ categories: [], inputs: [], entry_state: "historical_unavailable" })).toBeNull();
  });
});

describe("step list rows", () => {
  const record = (seq: number, overrides = {}) => ({ ...base, step_id: `s${seq}`, context_id: "c", run_id: "r", step_seq: seq, admitted_at: 1, agent_summary: null, input_tokens: 10, output_tokens: 5, ...overrides });

  it("names and finds a Step by its Context-wide number, as every other surface does", () => {
    const rows = stepListRows([record(40)], null);
    expect(rows[0]).toMatchObject({ number: 41, label: t("personal.stepNumber", { number: 41 }), tokens: 15 });
    expect(filterStepRows(rows, "41", "all")).toHaveLength(1);
    expect(filterStepRows(rows, "1", "all")).toHaveLength(0);
  });

  it("marks the Run's resting tail as waiting and a failed Step as failed", () => {
    const rows = stepListRows([record(0), record(1, { status: "failed" }), record(2)], { phase: "waiting", lastStepId: "s2" });
    expect(rows.map((row) => row.tone)).toEqual(["done", "danger", "wait"]);
    expect(filterStepRows(rows, "", "failed").map((row) => row.stepId)).toEqual(["s1"]);
    expect(filterStepRows(rows, "", "waiting").map((row) => row.stepId)).toEqual(["s2"]);
  });

  it("finds the matching Step in a large Run", () => {
    const many = stepListRows(Array.from({ length: 5000 }, (_, index) => record(index, { agent_summary: `summary ${index}` })), null);
    expect(filterStepRows(many, "summary 4999", "all").map((row) => row.stepId)).toEqual(["s4999"]);
  });
});
