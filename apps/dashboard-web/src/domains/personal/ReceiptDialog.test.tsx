// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { act, type ComponentProps } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import type { DashboardContextProgressViewOutput, DashboardContextResultViewOutput, DashboardContextSummaryViewOutput } from "@/generated/ui/schemas";
import { createApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { getPreferredTimeZone, setPreferredTimeZone } from "@/primitives/timeFormat";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { ReceiptDialog } from "./ReceiptDialog";
import { arrivals } from "./ReceiptHost";
import { layoutReceipt } from "./receiptImage";
import { buildReceipt, receiptLines, receiptText } from "./receiptModel";
import type { ActivityItem } from "./activityLine";
import { jobRecord } from "./jobRecord";
import { formatSpan } from "@/primitives/span";
import { formatTimes } from "./figures";

vi.mock("./PendingDecision", () => ({
  PendingDecision: ({ messageId }: { messageId: string }) => <button>{messageId}</button>,
}));

globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
afterEach(() => { vi.restoreAllMocks(); });

const target = { connectionId: "remote", contextId: "w", runId: null };
const run = { context_id: "w", run_id: "run", name: "Report", phase: "succeeded" as const, admitted_at: 1, started_at: 1, settled_at: 2, wait_reason: null, failure: null };
const progress = (overrides: Partial<DashboardContextProgressViewOutput> = {}): DashboardContextProgressViewOutput => ({ context_id: "w", observed_at: 9, cursor: "c", continuation_conditions: [], waits_only_for_reply: false, runs: [run], work_items: [], pending_requests: [], plan_counts: null, attention_run_id: null, ...overrides });
const summary = (overrides: Partial<DashboardContextSummaryViewOutput> = {}): DashboardContextSummaryViewOutput => ({ context_id: "w", cursor: "c", observed_at: 9, goal_status: "returned", created_at: 100, originating_requests: [], outcome_at: 4000, elapsed_seconds: 3900, active_seconds: 600, waiting_on_person_seconds: 300, step_count: 9, request_count: 1, open_request_count: 0, input_tokens: 48_000, output_tokens: 6_000, cost_basis: "estimated", cost: 0.41, ...overrides });
const result = { unseen: false, context_id: "w", source_context_id: "w", source_run_id: "run", result_id: "res", title: "Mismatches", resources: [{ resource_id: "r", name: "q3.md", media_type: "text/markdown" }], primary_resource_id: "r", work_item_id: null, version: 2, committed_at: 50 };
const delivery = (entry: DashboardContextResultViewOutput) => item("result_submission", {
  title: entry.title, version: entry.version, result: entry, work_item_id: entry.work_item_id,
  detail: { kind: "result", context_id: entry.context_id, result_id: entry.result_id },
});
let seq = 0;
const item = (kind: string, extra: Record<string, unknown>) => ({ kind, context_id: "w", message_id: `m${++seq}`, source_seq: seq, recorded_at: 1000 + seq, detail: { kind: "step", context_id: "w", run_id: "run", step_id: "s", observation: "current" }, ...extra });
const activity = () => { seq = 0; return [item("interaction_request", { title: "Skip rows?", permissions: [], current_handling: "answered" }), item("step", { run_id: "run", step_id: "s" }), delivery(result)]; };

async function open({ prog = progress(), sum = summary(), status = "idle", rows = activity(), results = [result], goal = "Check the export against the statement", onNavigate = vi.fn<ComponentProps<typeof ReceiptDialog>["onNavigate"]>(), onClose = vi.fn() }: { prog?: DashboardContextProgressViewOutput; sum?: DashboardContextSummaryViewOutput; status?: string; rows?: unknown[]; results?: DashboardContextResultViewOutput[]; goal?: string; onNavigate?: ComponentProps<typeof ReceiptDialog>["onNavigate"]; onClose?: () => void } = {}) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.itemReceipt("remote", "w", "work"), {
    workspace_title: "Q3 reconciliation", activity: rows, step_counts: {},
    stopped_run: prog.runs.find(candidate => candidate.run_id === prog.attention_run_id) ?? null,
    item: {
      context_id: "w", work_item_id: "work", goal, summary: sum, results,
      outcome: prog.pending_requests.length > 0 || sum.open_request_count > 0 ? "needs_you"
        : status === "failed" || status === "paused" ? "not_finished"
        : status === "waiting" ? "waiting"
        : status === "working" ? "running" : "delivered",
    },
  });
  const container = document.createElement("div"), root = createRoot(container);
  document.body.append(container);
  await act(async () => root.render(<QueryClientProvider client={client}><ReceiptDialog api={createApiClient("https://owner.example")} target={{ ...target, workItemId: "work" }} onClose={onClose} onNavigate={onNavigate} /></QueryClientProvider>));
  await act(async () => { await vi.waitFor(() => expect(container.querySelector(".receipt-paper")).not.toBeNull(), untilObserved); });
  return { container, onNavigate, done: async () => { await act(async () => root.unmount()); container.remove(); client.clear(); } };
}

const stamp = (view: Awaited<ReturnType<typeof open>>) => view.container.querySelector(".receipt-stamp")?.getAttribute("data-tone");

const toggle = (container: ParentNode, label: string) => [...container.querySelectorAll<HTMLButtonElement>("button[aria-controls]")].find(button => button.textContent?.trim() === label);

async function expandRecord(container: ParentNode) {
  const expand = toggle(container, t("personal.receipt.showRecord"));
  expect(expand?.getAttribute("aria-expanded")).toBe("false");
  await act(async () => expand?.click());
  expect(expand?.getAttribute("aria-expanded")).toBe("true");
}

it("puts the mark, outcome and share control in the header and opens results and Activity from their sections", async () => {
  const view = await open();
  const paper = view.container.querySelector(".receipt-paper");
  const header = paper?.querySelector("header");
  expect(header?.querySelector("h2")).not.toBeNull();
  expect(header?.querySelector("img")).not.toBeNull();
  expect(header?.querySelector(".receipt-stamp")?.getAttribute("data-tone")).toBe("ok");
  expect(header?.querySelector('button[aria-haspopup="menu"]')?.getAttribute("aria-label")).toBe(t("personal.receipt.share.label"));
  expect(paper?.querySelector(".receipt-actions, .receipt-foot, .receipt-end, footer")).toBeNull();
  expect(paper?.querySelectorAll("button.btn--primary, button.btn--secondary")).toHaveLength(0);
  expect(paper?.querySelector("section h3")?.textContent).toBe(t("personal.receipt.goal"));
  expect(paper?.querySelector(".personal-work-goal-text")?.textContent).toBe("Check the export against the statement");
  expect(paper?.querySelector("details")).toBeNull();
  const resultRow = paper?.querySelector<HTMLButtonElement>("ul .receipt-item");
  expect(resultRow?.querySelector("strong")?.textContent).toBe(result.title);
  await act(async () => resultRow?.click());
  expect(view.onNavigate).toHaveBeenCalledWith(target, "progress", { kind: "submission", submissionId: result.result_id });
  const activityLinks = paper?.querySelectorAll<HTMLAnchorElement>("section a");
  expect(activityLinks).toHaveLength(1);
  await act(async () => activityLinks?.[0]?.click());
  expect(view.onNavigate).toHaveBeenCalledWith(target, "records", expect.objectContaining({ kind: "history", workItemId: "work" }));
  const costRow = [...view.container.querySelectorAll(".work-figure")].find(row => row.firstElementChild?.textContent === t("personal.receipt.total.cost"));
  expect(costRow?.querySelector("dd")?.textContent).toBe("$0.41");
  await view.done();
});

it("keeps the Work goal visible and lets the person expand it", async () => {
  const goal = "Check each report carefully. ".repeat(12);
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(100);
  const view = await open({ goal });
  const goalText = view.container.querySelector(".personal-work-goal-text");
  const goalButton = view.container.querySelector<HTMLButtonElement>(".personal-work-goal-copy button");
  expect(goalText?.textContent).toBe(goal);
  expect(goalButton?.getAttribute("aria-expanded")).toBe("false");
  await act(async () => goalButton?.click());
  expect(goalButton?.getAttribute("aria-expanded")).toBe("true");
  await view.done();
});

it("starts with requests, answers, unique consecutive deliveries and the final stop on a long record", async () => {
  seq = 0;
  const request = item("interaction_request", { title: "Skip rows?", permissions: [], current_handling: "answered" });
  const answer = item("interaction_response", { request_title: "Skip rows?", request_permissions: [], summary: { intent: "choose_one", selected_label: "Skip", custom_text: "" } });
  const rows = [request, ...Array.from({ length: 15 }, (_, index) => [
    item("step", { run_id: "run", step_id: `s-${index}` }),
    item("event_fired", { event_id: `timer-${index}`, source_kind: "timer", action_kind: "msg" }),
  ]).flat(), answer, delivery(result),
  item("work_change", { message_name: "work.wait.registered", work_item_ids: ["w"], wait: { subjects: [{ kind: "event", event_id: "timer", source_kind: "timer" }] } }),
  delivery(result), item("step_outcome", { run_id: "run", step_id: "stop", terminal: { kind: "failed" } })];
  const failed = { ...run, phase: "failed" as const, failure: "x", failure_cause: "environment_failed" as const };
  const view = await open({ rows, results: [result, result], status: "failed", prog: progress({ runs: [failed], attention_run_id: "run" }) });
  const record = view.container.querySelector("ol");
  expect(record?.querySelectorAll('li[data-record-kind="fact"]')).toHaveLength(4);
  expect(record?.querySelectorAll('li:not([data-record-kind="fact"])')).toHaveLength(0);
  expect(record?.querySelector('[data-tone="stop"]')).not.toBeNull();
  expect(record?.querySelectorAll("button")).toHaveLength(4);
  expect([...record?.querySelectorAll("button") ?? []].filter(button => button.textContent?.includes(result.title))).toHaveLength(1);
  expect(view.container.querySelectorAll("ul .receipt-item")).toHaveLength(1);
  await expandRecord(view.container);
  expect(record?.querySelector('li[data-record-kind="hidden"]')).not.toBeNull();
  expect(record?.querySelector('li[data-record-kind="fired"]')).not.toBeNull();
  expect(view.container.querySelectorAll("section a")).toHaveLength(1);
  await act(async () => toggle(view.container, t("personal.receipt.hideRecord"))?.click());
  expect(record?.querySelectorAll("li")).toHaveLength(4);
  await view.done();
});

it("keeps each series at its latest version and expands the latest five to the complete delivery list", async () => {
  const newest = { ...result, series_id: "series", committed_at: 60 };
  const earlier = { ...newest, result_id: "old", version: 1, committed_at: 61 };
  const others = Array.from({ length: 5 }, (_, index) => ({ ...result, result_id: `other-${index}`, title: `Delivery ${index}`, committed_at: index }));
  const view = await open({ results: [newest, earlier, newest, ...others] });
  const titles = () => [...view.container.querySelectorAll("ul .receipt-item strong")].map(title => title.textContent);
  expect(titles()).toEqual([...others.slice(1).map(entry => entry.title), newest.title]);
  const expand = toggle(view.container, t("personal.receipt.showResults"));
  expect(expand?.getAttribute("aria-expanded")).toBe("false");
  await act(async () => expand?.click());
  expect(expand?.getAttribute("aria-expanded")).toBe("true");
  expect(titles()).toEqual([...others.map(entry => entry.title), newest.title]);
  await act(async () => view.container.querySelector<HTMLButtonElement>("ul li:last-child button")?.click());
  expect(view.onNavigate).toHaveBeenCalledWith(target, "progress", { kind: "submission", submissionId: newest.result_id });
  await view.done();
});

it("shows ten scheduled wakes and their span in one row before delivery", async () => {
  seq = 0;
  const rows = Array.from({ length: 10 }, (_, index) => {
    const runId = `timer-${index}`;
    const at = 1000 + index * 60;
    const firing = item("event_fired", { recorded_at: at, event_id: "minute", source_kind: "timer", action_kind: "msg" });
    const step = item("step", { recorded_at: at + 1, run_id: runId, step_id: runId, run_wake_message_id: firing.message_id });
    return [firing, step];
  }).flat();
  rows.push(item("result_submission", { recorded_at: 1600, title: "Mismatches", version: 2 }));
  const view = await open({ rows });
  await expandRecord(view.container);
  const record = [...view.container.querySelectorAll(".receipt-row")].map(row => row.textContent);
  expect(record).toHaveLength(2);
  expect(record[0]).toContain(formatTimes(10));
  expect(record[0]).toContain(formatSpan(540));
  expect(record[1]).toContain("Mismatches");
  await view.done();
});

it("keeps the backend's scheduled shell aggregate in the visible and exported receipt", async () => {
  const firing = item("event_fired", {
    event_id: "timer", source_kind: "timer", action_kind: "spawn",
    detail: { kind: "event_activity", context_id: "w", event_id: "timer", activity_id: "latest" },
    spawn: {
      subscription_name: "Check the export", occurrence_count: 10, attempted_count: 8,
      coalesced_count: 2, latest_status: "failed", pause_reason: "consecutive_failures",
      executing_seconds: 12, model_calls: 0,
    },
  });
  const view = await open({ rows: [firing], results: [] });
  const rendered = [...view.container.querySelectorAll<HTMLButtonElement>("button.receipt-row")];
  expect(rendered).toHaveLength(1);
  const model = buildReceipt({ workspace: "W", goal: "Check the export", summary: summary(), record: jobRecord([firing as unknown as ActivityItem], () => null), stopCause: null, results: [], outcome: { kind: "delivered", why: null } });
  for (const text of [rendered[0]?.textContent, receiptText(model)]) {
    expect(text).toContain("10 firings");
    expect(text).toContain("Failed");
    expect(text).toContain(t("personal.scheduledShell.executing", { duration: formatSpan(12) }));
    expect(text).toContain("0 model calls");
    expect(text).toContain("Paused after three failures");
  }
  await act(async () => rendered[0]?.click());
  expect(view.onNavigate).toHaveBeenCalledWith(target, "records", expect.objectContaining({ kind: "history", workItemId: "work", recordKey: expect.any(String) }));
  await view.done();
});

it("folds ten wakes when the job waits on its timer again after each one", async () => {
  seq = 0;
  const wait = (name: string, at: number) => item("work_change", { recorded_at: at, message_name: name, work_item_ids: ["w"], goal: "g", wait: { registered_at: at, subjects: [{ kind: "event", event_id: "minute", source_kind: "timer", source: null }] } });
  const rows: ReturnType<typeof item>[] = [wait("work.wait.registered", 999)];
  for (let index = 0; index < 10; index++) {
    const at = 1000 + index * 60;
    const firing = item("event_fired", { recorded_at: at, event_id: "minute", source_kind: "timer", action_kind: "msg" });
    rows.push(firing, wait("work.wait.resolved", at + 0.5));
    rows.push(item("step", { recorded_at: at + 1, run_id: `r${index}`, step_id: `s${index}`, run_wake_message_id: firing.message_id }));
    if (index < 9) rows.push(wait("work.wait.registered", at + 2));
  }
  rows.push(item("result_submission", { recorded_at: 1600, title: "Readings", version: 1 }));
  const view = await open({ rows });
  await expandRecord(view.container);
  const record = [...view.container.querySelectorAll(".receipt-row")].map(row => row.textContent ?? "");
  expect(record.filter(row => row.includes(formatTimes(10)))).toHaveLength(1);
  expect(record.at(-1)).toContain("Readings");
  expect(record.length).toBeLessThanOrEqual(4);
  await view.done();
});

/** A job that waits out each interval itself: a wait for a time, its resumption, and the Step it woke, `count` times. */
function timeWaits(count: number, { start = 1_796_036_864, every = 68, waited = 55, open = false } = {}) {
  seq = 0;
  const rows: ReturnType<typeof item>[] = [];
  const wait = (name: string, registered: number, at: number) => item("work_change", {
    recorded_at: at, message_name: name, work_item_ids: ["work"], goal: "g",
    wait: { registered_at: registered, deadline_at: null, subjects: [{ kind: "time", at: registered + waited }] },
  });
  for (let index = 0; index < count; index++) {
    const registered = start + index * every;
    rows.push(wait("work.wait.registered", registered, registered), wait("work.wait.resolved", registered, registered + waited));
    rows.push(item("step", { recorded_at: registered + waited + 1, run_id: "run", step_id: `s${index}` }));
  }
  if (open) rows.push(wait("work.wait.registered", start + count * every, start + count * every));
  return rows;
}

const shareAs = async (label: TranslationKey) => {
  await act(async () => document.querySelector<HTMLButtonElement>(".receipt-share > button")?.click());
  await act(async () => [...document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')].find(button => button.textContent === t(label))?.click());
};

it("folds ten waits for a time and their resumptions into one row with the count", async () => {
  const view = await open({ rows: timeWaits(10), results: [] });
  // Folded, the whole record is that one row, so there is nothing more to expand.
  expect(toggle(view.container, t("personal.receipt.showRecord"))).toBeUndefined();
  const rows = [...view.container.querySelectorAll(".receipt-list > li")];
  expect(rows).toHaveLength(1);
  expect(rows[0]?.getAttribute("data-record-kind")).toBe("waited");
  expect(rows[0]?.textContent).toContain(formatTimes(10));
  expect(rows[0]?.textContent).toContain(t("personal.record.every", { interval: formatSpan(68) }));
  expect(rows[0]?.textContent).toContain(t("personal.record.waitedInAll", { duration: formatSpan(550) }));
  await view.done();
});

it("shows the folded row in the collapsed record and in the image of a job made only of waits", async () => {
  const drawn: string[] = [];
  const context = new Proxy({ measureText: (text: string) => ({ width: text.length * 7 }), fillText: (text: string) => { drawn.push(text); } }, {
    get: (target, name) => name in target ? target[name as keyof typeof target] : () => undefined,
    set: () => true,
  });
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(context as never);
  vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(callback => callback(new Blob(["png"], { type: "image/png" })));
  Object.defineProperty(HTMLImageElement.prototype, "decode", { configurable: true, value: async () => undefined });
  Object.defineProperty(URL, "createObjectURL", { configurable: true, value: () => "blob:receipt" });
  Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: () => undefined });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  const view = await open({ rows: timeWaits(10), results: [] });
  const collapsed = [...view.container.querySelectorAll(".receipt-list > li")];
  expect(collapsed).toHaveLength(1);
  expect(collapsed[0]?.textContent).toContain(formatTimes(10));
  await shareAs("personal.receipt.share.saveImage");
  await act(async () => { await vi.waitFor(() => expect(drawn.join(" ")).toContain(formatTimes(10)), untilObserved); });
  expect(drawn).toContain(t("personal.receipt.record"));
  await view.done();
  delete (HTMLImageElement.prototype as { decode?: unknown }).decode;
});

it("keeps the only row of a record no rule names in the collapsed receipt", async () => {
  const view = await open({ rows: timeWaits(1), results: [] });
  const collapsed = [...view.container.querySelectorAll(".receipt-list > li")];
  expect(collapsed).toHaveLength(1);
  expect(collapsed[0]?.getAttribute("data-record-kind")).toBe("waited");
  await view.done();
});

it("states every time of a receipt with waits in one format, in English and in Chinese", async () => {
  const initial = getLocale();
  const zone = getPreferredTimeZone();
  setPreferredTimeZone("UTC");
  try {
    for (const locale of [Locale.EN, Locale.ZH_CN]) {
      setLocale(locale);
      // Afternoon times, where a 24-hour and a 12-hour clock disagree.
      const view = await open({ rows: timeWaits(3, { start: Date.UTC(2026, 10, 30, 19, 7) / 1000, open: true }), results: [] });
      await expandRecord(view.container);
      const text = view.container.querySelector(".receipt-list")?.textContent ?? "";
      const clocks = [...text.matchAll(/\d{1,2}:\d{2}(\s?[AP]M)?/g)];
      // The folded row's time, the open wait's time and the time it waits for.
      expect(clocks).toHaveLength(3);
      expect(new Set(clocks.map(clock => clock[1] === undefined ? "24-hour" : "12-hour")).size).toBe(1);
      await view.done();
    }
  } finally { setLocale(initial); setPreferredTimeZone(zone); }
});

it("shows four figures directly below the title on waiting and delivered receipts", async () => {
  for (const status of ["waiting", "idle"]) {
    const view = await open({ status, sum: summary({ active_seconds: 424987 }) });
    const figures = view.container.querySelector("header h2 + dl");
    expect(figures?.querySelectorAll("dd")).toHaveLength(4);
    expect(figures?.querySelector("dd")?.textContent).toBe(formatSpan(424987));
    const usage = [...(figures?.querySelectorAll(".work-figure") ?? [])].find(row => row.firstElementChild?.textContent === t("personal.receipt.total.usage"));
    expect(usage?.querySelector("dd")?.textContent).toContain("6K");
    expect(view.container.querySelectorAll(".receipt-paper dl")).toHaveLength(1);
    await view.done();
  }
});

it("shows an unanswered approval in the stamp and offers its response control", async () => {
  const fact = item("interaction_request", { title: "Write a file?", request_kind: "approval", permissions: [], channel_id: "operator", current_handling: "awaiting_response" });
  const view = await open({ rows: [fact], sum: summary({ goal_status: "pending", open_request_count: 1, outcome_at: null }) });
  expect(stamp(view)).toBe("ask");
  expect(view.container.querySelector("header dl")?.querySelectorAll("dd")).toHaveLength(4);
  expect(view.container.querySelector('ol button[data-tone="ask"]')).not.toBeNull();
  expect([...view.container.querySelectorAll("button")].some(button => button.textContent === fact.message_id)).toBe(true);
  await view.done();
});

it("prints a subscription amount and mark on successive lines", async () => {
  for (const basis of ["subscription", "billed"] as const) {
    const view = await open({ sum: summary({ cost_basis: basis, cost: 0.41 }) });
    const cost = [...view.container.querySelectorAll("header dd")].at(-1);
    expect(cost?.firstChild?.textContent).toBe("$0.41");
    expect(cost?.querySelector("span") !== null).toBe(basis === "subscription");
    await view.done();
  }
});

it("says a job no Step measured is not measured and its cost unknown instead of printing zeros", async () => {
  const view = await open({ sum: summary({ elapsed_seconds: null, active_seconds: 0, step_count: 0, input_tokens: 0, output_tokens: 0, cost: null, cost_basis: "unknown" }) });
  const figures = new Map([...view.container.querySelectorAll("header .work-figure")].map(row => [row.firstElementChild?.textContent, row.querySelector("dd")?.textContent]));
  expect(figures.get(t("personal.receipt.total.steps"))).toBe(t("personal.receipt.total.notMeasured"));
  expect(figures.get(t("personal.receipt.total.usage"))).toBe(t("personal.receipt.total.notMeasured"));
  expect(figures.get(t("personal.receipt.total.cost"))).toBe(t("personal.receipt.total.costUnknown"));
  await view.done();
});

it("states a finally failed job as not finished with its cause", async () => {
  const failed = { ...run, phase: "failed" as const, failure: "x", failure_cause: "environment_failed" as const };
  const view = await open({ prog: progress({ runs: [failed], attention_run_id: "run" }), sum: summary({ goal_status: "failed", outcome_at: 4000 }), status: "failed" });
  expect(stamp(view)).toBe("bad");
  expect(view.container.querySelector(".receipt-why")?.textContent).toBe(t("personal.runFailure.cause.environment_failed"));
  await view.done();
});

it("copies the receipt's lines as plain text through Share", async () => {
  const writeText = vi.fn(async () => undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  const view = await open();
  await act(async () => view.container.querySelector<HTMLButtonElement>(".receipt-share > button")?.click());
  await act(async () => [...document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')].find(button => button.textContent === t("personal.receipt.share.copyText"))?.click());
  expect(writeText).toHaveBeenCalledOnce();
  const text = (writeText.mock.calls[0] as unknown as [string])[0];
  expect(text).toContain("Check the export against the statement");
  expect(text).toContain("Mismatches");
  expect(text.indexOf("10m")).toBeLessThan(text.indexOf("Check the export"));
  await view.done();
});

it("closes on Escape and on a click beside the paper, with the dialog role on the paper alone", async () => {
  const closed = vi.fn();
  const view = await open({ onClose: closed });
  expect(view.container.querySelector('[role="dialog"]')?.querySelector(".receipt-paper")).not.toBeNull();
  expect(view.container.querySelector(".dialog-head, .modal-surface")).toBeNull();
  await act(async () => { document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); });
  expect(closed).toHaveBeenCalledTimes(1);
  await act(async () => view.container.querySelector<HTMLElement>(".receipt-scrim")?.click());
  expect(closed).toHaveBeenCalledTimes(2);
  await view.done();
});

it("speaks Simplified Chinese with the same rows", async () => {
  const initial = getLocale();
  setLocale(Locale.ZH_CN);
  try {
    const view = await open();
    expect(view.container.querySelector(".receipt-stamp")?.textContent).toBe(t("personal.receipt.outcomes.delivered"));
    expect(view.container.textContent).toContain("回执");
    await view.done();
  } finally { setLocale(initial); }
});

it("draws the header mark and outcome before the sections, with the goal limited to four lines", () => {
  const model = buildReceipt({ workspace: "W", goal: "Do it\nTwo\nThree\nFour\nFive", summary: summary(), record: [], stopCause: null, results: [], outcome: { kind: "delivered", why: null } });
  const lines = receiptLines(model);
  const { ops } = layoutReceipt(lines, text => text.length * 7);
  const drawn = ops.flatMap(op => op.kind === "text" || op.kind === "stamp" ? [op.text] : []).join(" ");
  for (const total of model.totals) expect(drawn).toContain(total.value);
  expect(drawn).toContain("Do it");
  expect(receiptText(model)).toContain("Do it");
  expect(drawn).toContain("Four…");
  expect(drawn).not.toContain("Five");
  const header = ops.slice(0, ops.findIndex(op => op.kind === "rule"));
  expect(header.some(op => op.kind === "mark")).toBe(true);
  expect(header.some(op => op.kind === "stamp")).toBe(true);
});

it("keeps every word of a long workspace name on the image", () => {
  const name = "Track BTC/USD for 10 minutes and report the high, the low and the trend";
  const model = buildReceipt({ workspace: name, goal: "Do it", summary: summary(), record: [], stopCause: null, results: [], outcome: { kind: "delivered", why: null } });
  const { ops } = layoutReceipt(receiptLines(model), text => text.length * 7);
  const drawn = ops.flatMap(op => op.kind === "text" ? [op.text] : []).join(" ");
  for (const word of name.split(" ")) expect(drawn).toContain(word);
});

it("announces a ticket only for a job that stopped working on a result, a question or a failure", () => {
  const entry = (state: "working" | "idle", overrides: Record<string, unknown> = {}) => ({ context_id: "w", layer: "workspace", lifecycle: "open", availability: "available", result_head_count: 0, pending_request_count: 0, failed_run_count: 0, waits_only_for_reply: false, latest_run: state === "working" ? { ...run, phase: "running" as const } : { ...run }, ...overrides }) as never;
  const seen = new Map([["w", { state: "working" as const, results: 0 }]]);
  expect(arrivals("remote", [entry("idle")], seen)).toHaveLength(0);
  expect(arrivals("remote", [entry("idle", { result_head_count: 1 })], seen)).toHaveLength(1);
  expect(arrivals("remote", [entry("idle", { pending_request_count: 1 })], seen)).toHaveLength(1);
  expect(arrivals("remote", [entry("idle", { failed_run_count: 1, latest_run: { ...run, phase: "failed" } })], seen)).toHaveLength(1);
  expect(arrivals("remote", [entry("working")], seen)).toHaveLength(0);
  // A job archived the moment it finished still announces its result.
  expect(arrivals("remote", [entry("idle", { result_head_count: 1, lifecycle: "closed" })], seen)).toHaveLength(1);
});

it("states the folded waits, the time and the usage in the reader's own whole figures, in English and in Chinese", async () => {
  const initial = getLocale();
  try {
    for (const locale of [Locale.EN, Locale.ZH_CN]) {
      setLocale(locale);
      const view = await open({ rows: timeWaits(4, { every: 8, waited: 7 }), results: [], sum: summary({ active_seconds: 321, input_tokens: 2892, output_tokens: 1446 }) });
      const row = view.container.querySelector(".receipt-list > li")?.textContent ?? "";
      expect(row).toContain(t("personal.record.every", { interval: formatSpan(8) }));
      expect(row).toContain(t("personal.record.waitedInAll", { duration: formatSpan(28) }));
      const figures = view.container.querySelector("header h2 + dl");
      const figure = (label: TranslationKey) => [...(figures?.querySelectorAll(".work-figure") ?? [])].find(item => item.firstElementChild?.textContent === t(label))?.querySelector("dd")?.textContent ?? "";
      const time = figure("personal.receipt.total.activeTime");
      expect(time).toBe(formatSpan(321));
      const shown = `${row} ${time}`;
      // Whole seconds only, and in Chinese no English unit beside a number.
      expect(shown).not.toMatch(/\d[.,]\d+\s?(s|秒)/);
      if (locale === Locale.ZH_CN) expect(shown).not.toMatch(/\d\s?[smhd]\b/);
      const usage = figure("personal.receipt.total.usage");
      expect(usage).toContain(locale === Locale.ZH_CN ? "2.9千" : "2.9K");
      expect(usage).toContain(locale === Locale.ZH_CN ? "1.4千" : "1.4K");
      // A figure's words are glued, so no line breaks inside one.
      expect(time).not.toMatch(/ /);
      await view.done();
    }
  } finally { setLocale(initial); }
});
