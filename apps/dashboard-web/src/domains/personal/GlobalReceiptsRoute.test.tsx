// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { DashboardContextDirectoryItemViewOutput, DashboardReceiptRowOutput } from "@/generated/ui/schemas";
import { queryKeys } from "@/infra/query/keys";
import { briefingDate } from "./BriefingCalendar";
import { readWorkspaceUrlSnapshot } from "@/app/workspaceUrlState";
import { briefingWindow } from "./activityQueries";
import { t } from "@/infra/i18n/t";
import { Locale, getLocale, setLocale } from "@/infra/i18n/locale";
import { GlobalReceiptsRoute } from "./GlobalReceiptsRoute";

const navigate = vi.hoisted(() => vi.fn());
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openContext: navigate }) }));
vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  const api = createApiClient("https://remote.example");
  return { useConnectionApi: () => ({ connectionId: "remote", api }) };
});

const workspace = (context_id: string, title: string, lifecycle: "open" | "closed"): DashboardContextDirectoryItemViewOutput =>
  ({ context_id, title, lifecycle, layer: "workspace", parent_context_id: null, instructions: null, revision: 1, availability: "available", waits_only_for_reply: false });
const workspaces = [{ ...workspace("first", "Research", "open"), descendant_context_ids: ["child"] }, workspace("other", "Operations", "open"), workspace("archived", "Old work", "closed")];
const item = (context_id: string, goal: string, outcome: DashboardReceiptRowOutput["outcome"], created_at: number): DashboardReceiptRowOutput => ({
  context_id, work_item_id: goal, goal, outcome, phase: "active", pending_requests: [], results: [], unseen: false, unread_message_count: 0, version: 0,
  summary: { context_id, cursor: "1", observed_at: 60, originating_requests: [], created_at, outcome_at: null,
    elapsed_seconds: 10, active_seconds: 5, waiting_on_person_seconds: 0, code_run_count: 1, request_count: 0, open_request_count: 0,
    input_tokens: 16, output_tokens: 5, cost_basis: "estimated", cost: 0.01, unmeasured_call_count: 0 },
});

const unmeasured = (context_id: string) => ({ ...item(context_id, "", "running", 0).summary, active_seconds: 0, code_run_count: 0, input_tokens: 0, output_tokens: 0, cost_basis: "unknown", cost: null });

beforeEach(() => { Element.prototype.scrollIntoView = vi.fn(); navigate.mockClear(); });
afterEach(() => { vi.restoreAllMocks(); });

async function render({ personal = { codeRuns: 0, seconds: 0 } }: { personal?: { codeRuns: number; seconds: number } } = {}) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  // The workspace directory never lists Personal; the page learns it from the Personal Context read.
  client.setQueryData(queryKeys.contextDirectory("remote"), { observed_at: 60, items: workspaces });
  client.setQueryData(queryKeys.personalContext("remote"), { context_id: "personal", layer: "personal", parent_context_id: null, title: null, instructions: "", lifecycle: "open", revision: 1, cursor: "1", observed_at: 60, application_count: 0, responsible: null });
  const rows = [
    item("first", "Timer check", "waiting", 20),
    item("child", "Waiting on approval", "needs_you", 25),
    { ...item("other", "Run the export", "running", 10), unread_message_count: 2, latest_unread_excerpt: "A note about the export" },
    item("archived", "Closed attempt", "not_finished", 30),
  ];
  const period = briefingWindow(briefingDate(Date.now() / 1000));
  client.setQueryData(["contexts", "remote", "receipt-period", period], { active_seconds: 30, code_run_count: 2, input_tokens: 120_000, output_tokens: 2_400, cost: 0.15, cost_basis: "billed", received_count: 2, answered_count: 1, recorded_days: [] });
  for (const row of rows) {
    client.setQueryData([...queryKeys.workspaceReceipts("remote", row.context_id), { ...period, include_open: false }], { context_id: row.context_id, title: row.goal, items: [row], unattributed: unmeasured(row.context_id) });
  }
  client.setQueryData([...queryKeys.workspaceReceipts("remote", "personal"), { ...period, include_open: false }], { context_id: "personal", title: "Personal", items: [],
    unattributed: { ...unmeasured("personal"), code_run_count: personal.codeRuns, active_seconds: personal.seconds, input_tokens: 12, output_tokens: 4, cost_basis: "billed", cost: personal.codeRuns === 0 ? null : 0.02 } });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><GlobalReceiptsRoute /></QueryClientProvider>));
  return {
    container,
    names: () => [...container.querySelectorAll(".receipt-directory-title strong")].map(node => node.textContent),
    done: async () => { await act(async () => root.unmount()); container.remove(); client.clear(); },
  };
}

it("includes open and unfinished Work without deliverables and opens the exact receipt", async () => {
  const view = await render();
  expect(view.names()).toEqual(["Waiting on approval", "Timer check", "Run the export", "Closed attempt"]);
  await act(async () => view.container.querySelector<HTMLButtonElement>(".receipt-directory-row")?.click());
  expect(navigate).toHaveBeenCalledWith({ connectionId: "remote", contextId: "child", inferenceId: null }, "progress", { kind: "receipt", workItemId: "Waiting on approval" });
  const waiting = [...view.container.querySelectorAll<HTMLButtonElement>("[aria-pressed]")].find(button => button.textContent?.startsWith(t("personal.receiptDirectory.states.waitingOnYou")));
  await act(async () => waiting?.click());
  expect(view.names()).toEqual(["Waiting on approval"]);
  await view.done();
});

it("filters by the workspace and applies the archived toggle to the same list", async () => {
  const view = await render();
  const archive = view.container.querySelector<HTMLInputElement>("input[type=checkbox]");
  await act(async () => archive?.click());
  expect(view.names()).toEqual(["Waiting on approval", "Timer check", "Run the export"]);
  const select = [...view.container.querySelectorAll<HTMLButtonElement>("button")].find(button => button.getAttribute("aria-label") === t("personal.resultWorkFilter"));
  await act(async () => select?.click());
  await act(async () => [...document.querySelectorAll<HTMLElement>('[role="option"]')].find(option => option.textContent === "Research")?.click());
  expect(view.names()).toEqual(["Waiting on approval", "Timer check"]);
  await view.done();
});

it("can collapse a workspace group and switch to recency across workspaces", async () => {
  const view = await render();
  const group = view.container.querySelector<HTMLDetailsElement>(".receipt-workspace-group");
  expect(group?.open).toBe(true);
  await act(async () => group?.querySelector("summary")?.click());
  expect(group?.open).toBe(false);
  const order = view.container.querySelector<HTMLButtonElement>(`[aria-label="${t("personal.receiptDirectory.order")}"]`);
  await act(async () => order?.click());
  await act(async () => document.querySelector<HTMLButtonElement>('[role="option"][data-value="recent"]')?.click());
  expect(view.names()).toEqual(["Closed attempt", "Waiting on approval", "Timer check", "Run the export"]);
  expect(view.container.querySelector(".receipt-workspace-group")).toBeNull();
  const unread = [...view.container.querySelectorAll<HTMLButtonElement>("button[aria-pressed]")].find(button => button.textContent?.startsWith(t("personal.receiptDirectory.states.unread")));
  await act(async () => unread?.click());
  expect(view.names()).toEqual(["Run the export"]);
  await view.done();
});

it("links the received and answered counts to Activity on the same dates", async () => {
  const view = await render();
  const from = briefingDate(Date.now() / 1000);
  try {
    const links = [...view.container.querySelectorAll<HTMLAnchorElement>(".work-figure a")];
    expect(links.map(link => Number(link.textContent))).toEqual([2, 1]);
    for (const [index, filter] of ["replies", "decisions"].entries()) {
      expect(readWorkspaceUrlSnapshot(links[index].search)).toMatchObject({
        center: "history", contextFocus: { kind: "history", filter, dates: { from, through: from } },
      });
    }
  } finally { await view.done(); }
});

it("lists a request Personal answered itself, which the period figures count, and opens its conversation", async () => {
  const view = await render({ personal: { codeRuns: 1, seconds: 4 } });
  const groups = [...view.container.querySelectorAll(".receipt-workspace-group h2")].map(node => node.textContent);
  expect(groups[0]).toBe(t("personal.personalAgent"));
  expect(view.names()).toContain(t("personal.receiptDirectory.conversation"));
  const conversation = [...view.container.querySelectorAll<HTMLButtonElement>(".receipt-directory-row")].find(row => row.textContent?.includes(t("personal.receiptDirectory.conversation")));
  expect(conversation?.closest("li")?.querySelector(".receipt-directory-number")?.textContent).toContain("4");
  await act(async () => conversation?.click());
  expect(navigate).toHaveBeenCalledWith({ connectionId: "remote", contextId: "personal", inferenceId: null }, "conversation");
  await view.done();
});

it("lists no conversation row where nothing outside Work was measured", async () => {
  const view = await render({ personal: { codeRuns: 0, seconds: 0 } });
  expect(view.names()).not.toContain(t("personal.receiptDirectory.conversation"));
  await view.done();
});

it.each([Locale.EN, Locale.ZH_CN])("states the period's cost with its model usage and no usage figure (%s)", async (locale) => {
  const previous = getLocale();
  setLocale(locale);
  const view = await render();
  try {
    const figures = view.container.querySelector(".work-figures--period");
    const usage = [...(figures?.querySelectorAll('[data-figure="cost"] dd > .work-figure-usage > span') ?? [])].map(part => part.textContent);
    expect(usage).toHaveLength(2);
    for (const part of usage) expect(part).toMatch(/\d/u);
    expect(figures?.querySelector('[data-figure="usage"]')).toBeNull();
  } finally {
    await view.done();
    setLocale(previous);
  }
});
