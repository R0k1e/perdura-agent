// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { untilObserved } from "@/__tests__/observedUpdate";
import { expectSharedSpan } from "@/__tests__/sharedDuration";
import { ModelFailureDetails, modelFailureEvidence } from "@/infra/platform/failurePresentation";
import type { DashboardRunSummaryViewOutput } from "@/generated/ui/schemas";
import { PageHead, type PageHeadStatus } from "@/shell/PageHead";
import { t } from "@/infra/i18n/t";
import { Locale, getLocale, setLocale } from "@/infra/i18n/locale";
import { planItemStatus, runStatus, stepStatus } from "./pageStatus";

const run: DashboardRunSummaryViewOutput = { context_id: "work", run_id: "run", name: "Import pages", phase: "succeeded", admitted_at: 100, started_at: 100, settled_at: 160, wait_reason: null, failure: null };
async function reasonOf(status: PageHeadStatus): Promise<string | null> {
  const container = document.createElement("div");
  const root = createRoot(container);
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  await act(async () => root.render(<PageHead title="Subject" status={status} />));
  const reason = container.querySelector(".page-head-reason")?.textContent ?? null;
  expect(container.querySelectorAll(".page-head-status")).toHaveLength(1);
  await act(async () => root.unmount());
  return reason;
}

it("heads a Run with its failure, else its wait reason, else its settled figures, and never a return", async () => {
  expect(await reasonOf(runStatus({ ...run, phase: "failed", failure: "RunFailed: 2 broken links" }, 2))).toBe("RunFailed: 2 broken links");
  expect(await reasonOf(runStatus({ ...run, phase: "waiting", settled_at: null, wait_reason: "Waiting for a confirmation" }, 1))).toBe("Waiting for a confirmation");
  expect(await reasonOf(runStatus(run, 3))).toContain("3");
  expect(await reasonOf(runStatus({ ...run, phase: "running", settled_at: null }, 1))).toBeNull();
});

it("heads a failed Step with the line after its executed boundary and its error text verbatim", async () => {
  const status = stepStatus({ status: "failed", terminal_error: { summary: "Return not taken at line 2: the value was not held.", executed_line_count: 1, category: "return", location: "line 2" } });
  expect(status.word).toContain("2");
  expect(await reasonOf(status)).toBe("Return not taken at line 2: the value was not held.");
  expect(stepStatus({ status: "completed", terminal_error: null }).tone).toBe("done");
});

it("states a failed model request's reason in the reader's language, with what the provider said as detail", async () => {
  const previous = getLocale();
  setLocale(Locale.ZH_CN);
  try {
    const refused = { code: "invalid_configuration" as const, attempts: null, upstream: "(HTTP 400, type=invalid_request_error) tool_choice: type \"any\" is not supported for this model." };
    const recordedClassSentence = "The model request failed.";
    const step = await reasonOf(stepStatus({ status: "error", terminal_error: { summary: recordedClassSentence, executed_line_count: null, category: "execution_failed", location: "LiveAgentStepExecution.run.decision", model_failure: refused } }));
    const failedRun = await reasonOf(runStatus({ ...run, phase: "failed", failure: recordedClassSentence, failure_cause: "model_request_failed", model_failure: refused }, 1));
    for (const reason of [step, failedRun]) {
      expect(reason).toContain(t("failure.modelRequest.invalid_configuration"));
      expect(reason).toContain(refused.upstream);
      expect(reason).not.toContain(recordedClassSentence);
    }
    const retried = await reasonOf(runStatus({ ...run, phase: "failed", failure: recordedClassSentence, model_failure: { code: "transport_failed", attempts: 10, upstream: null } }, 1));
    expect(retried).toContain(t("failure.modelRequest.transport_failed"));
    expect(retried).toContain("10");
  } finally {
    setLocale(previous);
  }
});

it("keeps a delivered version visible when the item reopens", () => {
  const item = { work_item_id: "report", goal: "Publish", phase: "completed" as const, result_version: 2, wait: null };
  expect(planItemStatus(item, [item]).tone).toBe("done");
  expect(planItemStatus(item, [item]).word).toContain("v2");
  const reopened = { ...item, phase: "active" as const };
  expect(planItemStatus(reopened, [reopened]).tone).toBe("active");
  expect(planItemStatus(reopened, [reopened]).word).toContain("v2");
});

it.each([Locale.EN, Locale.ZH_CN])("states a settled Run's time and a failed model request's elapsed time in the shared span format of %s", async (locale) => {
  const previous = getLocale();
  setLocale(locale);
  try {
    for (const seconds of [0.4, 452]) {
      expectSharedSpan(await reasonOf(runStatus({ ...run, started_at: 100, settled_at: 100 + seconds }, 2)) ?? "", seconds);
      const failure = { code: "transport_failed" as const, elapsed_ms: seconds * 1000, timeout_wait: "first_chunk" as const, timeout_seconds: seconds };
      const container = document.createElement("div");
      const root = createRoot(container);
      await act(async () => root.render(<ModelFailureDetails failure={failure} />));
      await vi.waitFor(() => expect(container.textContent).toContain(t("failure.modelFailureDetail.elapsed")), untilObserved);
      const lines = modelFailureEvidence(failure).split("\n");
      for (const label of ["failure.modelFailureDetail.elapsed", "failure.modelFailureDetail.timeoutWait"] as const) {
        const line = lines.find((entry) => entry.startsWith(t(label))) ?? "";
        expect(container.textContent).toContain(line);
        expectSharedSpan(line, seconds);
      }
      await act(async () => root.unmount());
    }
  } finally {
    setLocale(previous);
  }
});
