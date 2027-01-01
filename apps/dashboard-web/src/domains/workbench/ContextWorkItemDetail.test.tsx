// @vitest-environment jsdom
import type { DashboardContextWorkItemDetailViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
const state = vi.hoisted(() => ({
  item: { work_item_id: "review", goal: "Compare evidence", context_id: "work", phase: "active", availability: "ready", origin: "agent", cancellation_outcome: null, created_by_inference_id: "plan-run", done_when: ["Cite sources"], result_ids: ["report"], wait: null, refs: [], evidence: [], created_from: null,
    code_runs: [{ context_id: "work", inference_id: "plan-run", code_run_id: "opaque", number: 3, origin: "inference", wake_kind: "code", title: "Compare recorded sources", status: "succeeded", submitted_at: 1793173200, started_at: 1793173200, settled_at: 1793173201, operations: [], work_item_transitions: [{ work_item_id: "review", transition: "created" }, { work_item_id: "review", transition: "started" }] }] } as DashboardContextWorkItemDetailViewOutput,
}));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: {} }) }));
vi.mock("@tanstack/react-query", () => ({ useQuery: () => ({ isPending: false, isError: false, isSuccess: true, data: state.item }) }));
vi.mock("@/domains/personal/contextQueries", () => ({
  useContextProgressQuery: () => ({ isPending: false, isError: false, isSuccess: true, data: { continuation_conditions: [], work_items: [state.item, { work_item_id: "collect", goal: "Collect sources", phase: "completed", result_ids: [], wait: null }] } }),
  useContextRunsQuery: () => ({ data: { items: [{ inference_id: "plan-run", name: "Survey and plan" }] } }),
  useContextResultsQuery: () => ({ data: { items: [{ result_id: "report", title: "Evidence report" }] } }),
}));
import { ContextWorkItemDetail } from "./ContextWorkItemDetail";

it("opens a plan item as a page: conditions, results and the CodeRuns that changed it", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); const root = createRoot(container); const navigate = vi.fn();
  const target = { connectionId: "remote", contextId: "work", inferenceId: null };
  await act(async () => root.render(<ContextWorkItemDetail target={target} workItemId="review" onNavigate={navigate} />));
  expect(container.querySelector(".page-head h2")?.textContent).toBe("Compare evidence");
  expect(container.querySelector(".page-head-status")?.getAttribute("data-tone")).toBe("active");
  expect(container.querySelector(".page-head-meta")?.textContent).toContain("Survey and plan");
  expect([...container.querySelectorAll(".subject-bullets li")].map((node) => node.textContent)).toEqual(["Cite sources"]);
  const rows = [...container.querySelectorAll<HTMLElement>(".subject-rows > li")];
  expect(rows.map((row) => row.querySelector("button")?.textContent)).toEqual(["Evidence report", expect.stringContaining("Compare recorded sources")]);
  await act(async () => rows[0]?.querySelector("button")?.click());
  expect(navigate).toHaveBeenLastCalledWith(target, "progress", { kind: "submission", submissionId: "report" });
  await act(async () => rows[1]?.querySelector("button")?.click());
  expect(navigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: "work", inferenceId: "plan-run" }, "records", { kind: "code_run", codeRunId: "opaque" });
  expect(container.querySelectorAll("pre, details")).toHaveLength(0);
  await act(async () => root.unmount());
});

it("opens linked evidence at its canonical message and preserves full record dates", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container), navigate = vi.fn();
  const target = { connectionId: "remote", contextId: "work", inferenceId: null };
  const original = state.item;
  state.item = { ...original, phase: "cancelled", cancellation_outcome: "failed", evidence: [{ ref: "original", message_id: "source", channel_id: "channel", sender: "Reviewer", preview: "Checks found a missing input" }, { ref: "unavailable", message_id: null, channel_id: null, sender: null, preview: "Older source" }] };
  try {
    await act(async () => root.render(<ContextWorkItemDetail target={target} workItemId="review" onNavigate={navigate} />));
    expect(container.textContent).toContain(t("personal.workCancellation.failed"));
    expect(container.textContent).toContain("Reviewer");
    expect(container.textContent).toContain(t("personal.workEvidenceUnavailable"));
    expect(container.textContent).toContain(formatAbsoluteInstant(1793173200));
    const source = [...container.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "Checks found a missing input");
    await act(async () => source?.click());
    expect(navigate).toHaveBeenLastCalledWith(target, "conversation", { kind: "message", channelId: "channel", messageId: "source" });
  } finally { state.item = original; await act(async () => root.unmount()); }
});
