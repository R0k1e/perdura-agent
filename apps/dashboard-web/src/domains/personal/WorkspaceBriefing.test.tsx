// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import type { DashboardContextDirectoryItemViewOutput, DashboardContextProgressViewOutput, DashboardContextResultViewOutput, DashboardReceiptRowOutput } from "@/generated/ui/schemas";
import { createApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";

import { ReceiptDialog } from "./ReceiptDialog";
import { WorkspaceBriefing } from "./WorkspaceBriefing";

const openCenter = vi.hoisted(() => vi.fn());
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openCenter }) }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: createApiClient("https://owner.example") }) }));
vi.mock("./PendingDecision", () => ({ PendingDecision: ({ messageId, contextId, channelId }: { messageId: string; contextId: string; channelId: string }) => <div data-request={messageId} data-owner={contextId} data-channel={channelId} /> }));

afterEach(() => { vi.restoreAllMocks(); openCenter.mockClear(); });

const target = { connectionId: "remote", contextId: "workspace", runId: null };
const run = { context_id: "workspace", run_id: "run", name: "Report", phase: "succeeded" as const, admitted_at: 1, started_at: 1, settled_at: 2, wait_reason: null, failure: null };
const result = (id: string): DashboardContextResultViewOutput => ({ unseen: false, context_id: "worker", source_context_id: "worker", source_run_id: "execution", result_id: id, title: `Report ${id}`, resources: [{ resource_id: `${id}-body`, name: "findings.md", media_type: "text/markdown" }], primary_resource_id: `${id}-body`, work_item_id: "work", version: 1, committed_at: 1 });
const progressOf = (overrides: Partial<DashboardContextProgressViewOutput> = {}): DashboardContextProgressViewOutput => ({ context_id: "workspace", observed_at: 1, cursor: "cursor", continuation_conditions: [], waits_only_for_reply: false, runs: [run], work_items: [], pending_requests: [], plan_counts: null, attention_run_id: null, ...overrides });

const receiptSummary = { context_id: "workspace", cursor: "cursor", observed_at: 1, goal_status: "pending" as const, created_at: 1, originating_requests: [], outcome_at: null, elapsed_seconds: 60, active_seconds: 1, waiting_on_person_seconds: 1, step_count: 1, request_count: 0, open_request_count: 0, input_tokens: 12, output_tokens: 8, cost: 0.02, cost_basis: "billed" as const };
const row = (goal: string, outcome: DashboardReceiptRowOutput["outcome"], updated_at: number, extra: Partial<DashboardReceiptRowOutput> = {}): DashboardReceiptRowOutput => ({
  context_id: "workspace", work_item_id: goal, goal, phase: "active", outcome, updated_at, summary: receiptSummary, results: [], pending_requests: [], unseen: false, unread_message_count: 0, version: 0, ...extra,
});

async function render({ progress = progressOf(), rows = [] as DashboardReceiptRowOutput[], status = "idle", goal = "Write a report", directory = [] as DashboardContextDirectoryItemViewOutput[], folder = null as string | null } = {}) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const writes: { path: string; body: unknown }[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    const path = new URL(String(input)).pathname;
    if (init?.method === "POST" && path.endsWith(":retry")) { writes.push({ path, body: JSON.parse(String(init.body)) }); return Response.json({ context_id: "workspace", control_revision: 2, status: "working", goal_status: "pending" }); }
    if (init?.method === "POST" || init?.method === "PATCH") { writes.push({ path, body: JSON.parse(String(init.body)) }); return Response.json({ context_id: "workspace", title: "W", goal, revision: 2, title_source: "manual", message_id: "m", channel_id: "c" }); }
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "conversation", name: "Conversation", members: [], created_at: 1, is_default: true }]);
    if (path.endsWith("/steps")) return Response.json({ context_id: "workspace", run_id: "failed", observed_at: 1, items: [{ context_id: "workspace", run_id: "failed", step_id: "first", step_seq: 0, status: "completed", admitted_at: 1 }, { context_id: "workspace", run_id: "failed", step_id: "broken", step_seq: 1, status: "failed", admitted_at: 2 }], next_cursor: null });
    if (path.endsWith("/events")) return Response.json([]);
    if (path.includes("/resources/")) return new Response("Recorded findings", { headers: { "Content-Type": "text/markdown" } });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.contextResults("remote", "workspace"), { context_id: "workspace", cursor: "cursor", observed_at: 1, items: [] });
  client.setQueryData(queryKeys.contextDetail("remote", "workspace"), { context_id: "workspace", layer: "workspace", parent_context_id: null, title: "W", goal, lifecycle: "open", revision: 1, cursor: "c", observed_at: 1, application_count: 0, responsible: null, ...(folder === null ? {} : { workspace_folder: { path: folder, git_repository: false } }) });
  client.setQueryData(queryKeys.contextState("remote", "workspace"), { context_id: "workspace", control_revision: 1, status, goal_status: "pending" });
  client.setQueryData(queryKeys.workspaceReceipts("remote", "workspace"), { context_id: "workspace", title: "W", items: rows, totals: receiptSummary, unattributed: { ...receiptSummary, active_seconds: 0, step_count: 0 }, pending_requests: progress.pending_requests });
  client.setQueryData([...queryKeys.contextRun("remote", "workspace", "failed"), "steps"], { pages: [{ items: [{ step_id: "first", step_seq: 0, status: "completed" }, { step_id: "broken", step_seq: 1, status: "failed" }] }], pageParams: [null] });
  const container = document.createElement("div"), root = createRoot(container), navigate = vi.fn();
  await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceBriefing api={createApiClient("https://owner.example")} target={target} progress={progress} directory={directory} onNavigate={navigate} /></QueryClientProvider>));
  await act(async () => { await vi.waitFor(() => expect(container.querySelector(".workspace-overview")).not.toBeNull(), untilObserved); });
  return { container, navigate, writes, done: async () => { await act(async () => root.unmount()); client.clear(); } };
}

it("shows each Work item once in attention order and opens its receipt", async () => {
  const rows = [row("Timer item", "waiting", 10), row("Running item", "running", 2), row("Approval item", "needs_you", 1), row("Delivered item", "delivered", 12, { results: [result("delivered")] }), row("Unfinished item", "not_finished", 5)];
  const view = await render({ rows });
  const buttons = [...view.container.querySelectorAll<HTMLButtonElement>(".receipt-directory-row")];
  expect(buttons.map(button => button.querySelector("strong")?.textContent)).toEqual([
    "Approval item", "Running item", "Delivered item", "Timer item", "Unfinished item",
  ]);
  await act(async () => buttons[0]?.click());
  expect(view.navigate).toHaveBeenCalledWith(target, "progress", { kind: "receipt", workItemId: "Approval item" });
  await view.done();
});

it("filters the Work list by state and finds a delivered file by name", async () => {
  const view = await render({ rows: [
    row("Timer item", "waiting", 10), row("Delivered item", "delivered", 12, { results: [result("delivered")] }),
    row("Unfinished item", "not_finished", 5),
  ] });
  const filter = (label: string) => [...view.container.querySelectorAll<HTMLButtonElement>("button[aria-pressed]")].find(button => button.textContent?.startsWith(label));
  await act(async () => filter(t("personal.receiptDirectory.states.inProgress"))?.click());
  expect([...view.container.querySelectorAll(".receipt-directory-title strong")].map(node => node.textContent)).toEqual(["Timer item"]);
  await act(async () => filter(t("personal.receiptDirectory.states.all"))?.click());
  const input = view.container.querySelector<HTMLInputElement>("input[type=search]");
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, "findings.md");
  await act(async () => input?.dispatchEvent(new Event("input", { bubbles: true })));
  expect([...view.container.querySelectorAll(".receipt-directory-title strong")].map(node => node.textContent)).toEqual(["Delivered item"]);
  await view.done();
});

it("pages through pending responses and opens the selected request’s Work receipt", async () => {
  const requests = ["workspace", "child"].map((context_id, index) => ({ context_id, channel_id: "channel", message_id: `request-${index}`, title: `Confirm scope ${index}`, description: "Choose a scope", permissions: [], asked_at: 10 - index }));
  const view = await render({ progress: progressOf({ pending_requests: requests }), rows: [row("Source review", "needs_you", 1, { pending_requests: [requests[0]!] })] });
  const shown = () => [...view.container.querySelectorAll("[data-request]")].map(node => [node.getAttribute("data-owner"), node.getAttribute("data-request")]);
  const control = (label: string) => [...view.container.querySelectorAll<HTMLButtonElement>("button")].find(button => button.getAttribute("aria-label") === label);
  expect(shown()).toEqual([["child", "request-1"]]);
  await act(async () => control(t("personal.openRequests.next"))?.click());
  expect(shown()).toEqual([["workspace", "request-0"]]);
  await act(async () => control(t("personal.openRequests.previous"))?.click());
  expect(shown()).toEqual([["child", "request-1"]]);
  await act(async () => control(t("personal.openRequests.next"))?.click());
  await act(async () => view.container.querySelector<HTMLButtonElement>(".workspace-request-source")?.click());
  expect(view.navigate).toHaveBeenCalledWith(target, "progress", { kind: "receipt", workItemId: "Source review" });
  await view.done();
});

it("states a failed job's cause, retries through the retry control and links to settings and the failed step", async () => {
  const failed = { ...run, run_id: "failed", phase: "failed" as const, failure: "Run environment unavailable; stage=lifecycle reason=hatch_build.py:165", failure_cause: "environment_failed" as const };
  const view = await render({ progress: progressOf({ runs: [run, { ...failed, admitted_at: 5 }] }), status: "failed" });
  const card = view.container.querySelector(".workspace-overview-failure");
  expect(card?.querySelector(".run-failure-cause")).not.toBeNull();
  const diagnosticText = failed.failure;
  expect(card?.querySelector(".failure-note__details")?.textContent).toContain(diagnosticText);
  const [retry, settings, step] = [...(card?.querySelectorAll<HTMLButtonElement>("button") ?? [])];
  await act(async () => settings?.click());
  expect(openCenter).toHaveBeenCalledWith("settings", "push", { settingsSection: "models" });
  await act(async () => step?.click());
  expect(view.navigate).toHaveBeenCalledWith({ ...target, runId: "failed" }, "records", { kind: "step", stepId: "broken" });
  await act(async () => retry?.click());
  await vi.waitFor(() => expect(view.writes).toEqual([{ path: "/ui-api/v1/contexts/workspace:retry", body: { expected_revision: 1 } }]), untilObserved);
  await view.done();
});

it("quotes the Agent's own reason when it reported the failure, and offers no Try again", async () => {
  const failed = { ...run, run_id: "failed", phase: "failed" as const, failure: "The export folder does not exist", failure_cause: "agent_reported" as const };
  const view = await render({ progress: progressOf({ runs: [{ ...failed, admitted_at: 5 }] }), status: "failed" });
  const card = view.container.querySelector(".workspace-overview-failure");
  expect(card?.querySelector(".run-failure-reason")?.textContent).toBe(failed.failure);
  expect([...(card?.querySelectorAll("button") ?? [])].some(button => button.textContent === t("personal.overview.tryAgain"))).toBe(false);
  await view.done();
});

it("names a missing workspace folder as the cause, with putting it back and trying again as the remedy", async () => {
  const folder = "/srv/projects/folder-a";
  const failed = { ...run, run_id: "failed", phase: "failed" as const, failure: "FileNotFoundError: The workspace folder is missing", failure_cause: "workspace_folder_missing" as const, admitted_at: 5 };
  const owner: DashboardContextDirectoryItemViewOutput = { context_id: "workspace", parent_context_id: null, layer: "workspace", title: "W", goal: "Write a report", lifecycle: "open", revision: 1, availability: "available", waits_only_for_reply: false, failed_run_count: 1, latest_run: failed };
  const view = await render({ progress: progressOf({ runs: [failed], attention_run_id: "failed" }), status: "failed", directory: [owner], folder });
  await vi.waitFor(() => {
    const card = view.container.querySelector(".workspace-overview-failure");
    expect(card?.querySelector(".run-failure-cause")?.textContent).toBe(t("personal.runFailure.cause.workspace_folder_missing"));
    expect(card?.textContent).toContain(folder);
    const labels = [...(card?.querySelectorAll("button") ?? [])].map(button => button.textContent);
    expect(labels).toContain(t("personal.overview.tryAgain"));
    expect(labels).not.toContain(t("personal.overview.modelSettings"));
  }, untilObserved);
  // The failed work no Work item owns is listed as unfinished, and counted there.
  const notFinished = [...view.container.querySelectorAll<HTMLButtonElement>(".receipt-filter-row button")].find(button => button.textContent?.startsWith(t("personal.receiptDirectory.states.notFinished")));
  expect(notFinished?.textContent).toBe(`${t("personal.receiptDirectory.states.notFinished")} 1`);
  const conversation = view.container.querySelector(".receipt-directory-row .receipt-directory-state");
  expect(conversation?.getAttribute("data-tone")).toBe("danger");
  await view.done();
});

it("offers a workspace with no job its description, whose Start is the goal edit", async () => {
  const view = await render({ progress: progressOf({ runs: [] }), goal: "" });
  const form = view.container.querySelector<HTMLFormElement>(".workspace-overview-start form");
  const control = form?.querySelector("textarea");
  expect(form?.querySelector<HTMLButtonElement>('button[type="submit"]')?.disabled).toBe(true);
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(control, "Count the errors");
  await act(async () => control?.dispatchEvent(new Event("input", { bubbles: true })));
  await act(async () => form?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  await vi.waitFor(() => expect(view.writes).toEqual([{ path: "/ui-api/v1/contexts/workspace", body: { expected_revision: 1, goal: "Count the errors" } }]), untilObserved);
  await view.done();
});

it("states the same active time on a Work row and on the receipt the row opens", async () => {
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  // The job ran for under a second of a longer span: active time rounds down where the span would round up.
  const summary = { ...receiptSummary, goal_status: "returned" as const, outcome_at: 3, elapsed_seconds: 1.4, active_seconds: 0.4 };
  const view = await render({ rows: [row("Delivered item", "delivered", 12, { summary })] });
  const cell = view.container.querySelector(".receipt-directory-entry .receipt-directory-number");
  const label = cell?.querySelector(".sr-only")?.textContent?.trim();
  const listed = [...(cell?.childNodes ?? [])].filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent).join("");
  await act(async () => view.container.querySelector<HTMLButtonElement>(".receipt-directory-row")?.click());
  const [opened, , focus] = view.navigate.mock.calls[0] as [typeof target, string, { kind: string; workItemId: string }];
  expect(focus.kind).toBe("receipt");
  await view.done();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.itemReceipt(opened.connectionId, opened.contextId, focus.workItemId), {
    workspace_title: "W", activity: [], step_counts: {}, stopped_run: null,
    item: { context_id: opened.contextId, work_item_id: focus.workItemId, goal: "Delivered item", summary, results: [], outcome: "delivered" },
  });
  const container = document.createElement("div"), root = createRoot(container);
  document.body.append(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ReceiptDialog api={createApiClient("https://owner.example")} target={{ ...opened, workItemId: focus.workItemId }} onClose={vi.fn()} onNavigate={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".receipt-paper .work-figure")).not.toBeNull(), untilObserved); });
    const figures = new Map([...container.querySelectorAll(".receipt-paper .work-figure")].map(figure => [figure.querySelector("dt")?.textContent, figure.querySelector("dd")?.textContent]));
    expect(listed).not.toBe("");
    expect(figures.get(label)).toBe(listed);
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});
