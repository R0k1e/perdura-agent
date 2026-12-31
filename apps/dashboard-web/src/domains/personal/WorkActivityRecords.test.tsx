// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { DashboardWorkActivityPageOutput, PermissionRequestOutput } from "@/generated/ui/schemas";
import type { WorkHistorySelection } from "@/app/contextTarget";

const hooks = vi.hoisted(() => ({ activity: vi.fn(), inferences: vi.fn(), messages: vi.fn() }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: {}, connectionId: "remote" }) }));
vi.mock("./activityQueries", async (original) => ({ ...await original<typeof import("./activityQueries")>(), useContextActivity: hooks.activity, useGlobalActivity: hooks.activity }));
vi.mock("./contextQueries", () => ({ useContextRunsQuery: hooks.inferences, useContextProgressQuery: () => ({ data: undefined }), useContextDirectoryQuery: () => ({ data: undefined }), usePersonalContextQuery: () => ({ data: undefined }), useContextTitle: () => (_connectionId: string, _contextId: string, observed?: string | null) => observed ?? "Work source" }));
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { flushSync } from "react-dom";
import { GlobalActivityRecords, WorkActivityRecords } from "./WorkActivityRecords";
import { expectSharedSpan } from "@/__tests__/sharedDuration";
import { untilObserved } from "@/__tests__/observedUpdate";

type Item = DashboardWorkActivityPageOutput["items"][number];
const target = { connectionId: "remote", contextId: "owner", inferenceId: null };
const associations = { plans: { availability: "available", references: [] }, results: { availability: "available", references: [] } } satisfies Item["associations"];
const DAY = 86_400;
const codeRun = (id: string, run: string, index: number, at: number, terminal: "succeeded" | "failed" | null = "succeeded", summary: string | null = `CodeRun ${id} summary`) => ({
  associations, kind: "code_run", category: "progress", context_id: "owner", message_id: `start-${id}`, source_seq: at, recorded_at: at,
  inference_id: run, code_run_id: id, number: index, origin: "inference", title: summary, work_item_ids: [],
  terminal: terminal === null ? null : { message_id: `end-${id}`, source_seq: at + 1, recorded_at: at + 1, status: terminal },
  detail: { kind: "code_run", context_id: "owner", inference_id: run, code_run_id: id, observation: "current" },
}) satisfies Item;
const result = (id: string, at: number) => ({
  associations, kind: "result_submission", category: "results", context_id: "owner", message_id: id, source_seq: at, recorded_at: at,
  title: "Release notes", version: 2, work_item_id: "result-work", source_context_id: "owner", source_inference_id: "survey",
  detail: { kind: "result", context_id: "owner", result_id: id, observation: "current" },
}) satisfies Item;
const fired = { associations, kind: "event_fired", category: "progress", context_id: "owner", message_id: "fired", source_seq: 50, recorded_at: 10 * DAY + 50, event_id: "daily", source_kind: "file", source: { kind: "file", root: "run_workdir", paths: ["inbox/notes.md"], changes: ["created"], recursive: true }, action_kind: "wake", detail: { kind: "event_activity", context_id: "owner", event_id: "daily", activity_id: "a1", observation: "current" } } satisfies Item;
const run = (id: string, name: string, at: number, phase: "succeeded" | "failed", failure: string | null = null) => ({ context_id: "owner", inference_id: id, name, phase, admitted_at: at, started_at: at, settled_at: at + 60, wait_reason: null, failure });

const nextPage = vi.fn();
const resetSelection = vi.fn();
function query(items: readonly Item[], hasNextPage = false, since: number | null = null) {
  return { isPending: false, isError: false, isFetchNextPageError: false, isFetchingNextPage: false, error: null, hasNextPage, fetchNextPage: nextPage, refetch: vi.fn(), resetSelection, data: { pages: [{ context_id: "owner", filter: "all", creation_evidence: "available", source_high_water: 100, items, next_cursor: hasNextPage ? "next" : null, since }] } };
}
let observed: ((entries: { isIntersecting: boolean }[]) => void) | null = null;
class Observer { constructor(callback: (entries: { isIntersecting: boolean }[]) => void) { observed = callback; } observe() {} disconnect() { observed = null; } }
let queryClient: QueryClient;
let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("IntersectionObserver", Observer);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  queryClient = new QueryClient();
  container = document.createElement("div"); document.body.append(container);
  root = createRoot(container);
  hooks.inferences.mockReturnValue({ data: { items: [run("survey", "Survey", 10 * DAY + 10, "succeeded"), run("import", "Import pages", 9 * DAY, "failed", "web.request: 401 Unauthorized")] } });
  hooks.messages.mockReturnValue({ data: { pages: [{ items: [], unread_count: 0, period_count: 0, incomplete: false }] }, hasNextPage: false, isPending: false, isError: false });
  nextPage.mockReset(); resetSelection.mockReset();
});
afterEach(async () => { await act(async () => root.unmount()); queryClient.clear(); container.remove(); vi.unstubAllGlobals(); });

async function render(selection: WorkHistorySelection = { filter: "all", range: "all", workItemId: null, eventId: null }) {
  const navigate = vi.fn(); const onSelection = vi.fn();
  await act(async () => root.render(<QueryClientProvider client={queryClient}><WorkActivityRecords target={target} selection={selection} onSelection={onSelection} onNavigate={navigate} /></QueryClientProvider>));
  return { navigate, onSelection };
}

const rowKind = (row: Element) => row.classList.contains("records-day") ? "day" : row.querySelector(".records-row--group") !== null ? "replies" : row.querySelector(".records-run") !== null ? "run" : "fact";
const memberRows = () => [...container.querySelectorAll<HTMLButtonElement>(".records-group-members .records-row")];

it.each([Locale.EN, Locale.ZH_CN])("groups just the context-full parts in %s and opens each exact inference", async (locale) => {
  const initial = getLocale();
  setLocale(locale);
  try {
    const part = (id: string, offset: number) => run(id, "Review both bills", 10 * DAY + offset, "succeeded");
    hooks.inferences.mockReturnValue({ data: { items: [
      part("retry", 6),
      { ...run("last", "Review both bills", 10 * DAY + 5, "failed", "Failed request"), first_inference_id: "first" },
      { ...part("cleanup", 4), maintenance: true },
      { ...part("middle", 3), first_inference_id: "first" },
      part("first", 2),
      part("recovered", 1),
    ] } });
    hooks.activity.mockReturnValue(query([]));
    const { navigate } = await render({ filter: "inferences", range: "all", workItemId: null, eventId: null });
    const rows = [...container.querySelectorAll(".records-entry")];
    expect(rows).toHaveLength(4);
    expect(rows[1]?.textContent).toContain("Review both bills");
    expect(rows[1]?.textContent).toContain(t("personal.runPhase.failed"));
    expect(rows[2]?.textContent).toContain(t("personal.activityLine.trigger.maintenance"));
    await act(async () => rows[1]?.querySelector("button")?.click());
    const members = memberRows();
    expect(members).toHaveLength(3);
    expect(members[0]?.textContent).toContain(t("personal.runPhase.failed"));
    expect(new Set(members.map(member => member.textContent)).size).toBe(3);
    for (const [index, id] of ["last", "middle", "first"].entries()) {
      await act(async () => members[index]?.click());
      expect(navigate).toHaveBeenLastCalledWith({ ...target, inferenceId: id }, "records", { kind: "inference" });
    }
  } finally {
    setLocale(initial);
  }
});

it("keeps the code and hides earlier parts outside the selected range", async () => {
  const at = 10 * DAY;
  hooks.inferences.mockReturnValue({ data: { items: [
    { ...run("next", "Review bills", at + 2, "succeeded"), first_inference_id: "first" },
    run("first", "Review bills", at, "succeeded"),
  ] } });
  const code = codeRun("step", "first", 0, at + 1);
  hooks.activity.mockReturnValue(query([code]));
  await render();
  expect(container.querySelectorAll('[data-kind="code_run"]')).toHaveLength(1);
  expect(container.querySelector(".records-row--group")).not.toBeNull();
  hooks.activity.mockReturnValue(query([], false, at + 1));
  const { navigate } = await render();
  expect(container.querySelector(".records-row--group")).toBeNull();
  const visible = container.querySelectorAll<HTMLButtonElement>(".records-run");
  expect(visible).toHaveLength(1);
  await act(async () => visible[0]?.click());
  expect(navigate).toHaveBeenCalledWith({ ...target, inferenceId: "next" }, "records", { kind: "inference" });
});

it("offers a retry at the end of records whose creation evidence is unavailable", async () => {
  const activity = query([result("notes", 10 * DAY + 40)]);
  activity.data.pages[0]!.creation_evidence = "unavailable";
  hooks.activity.mockReturnValue(activity);
  await render();
  const end = container.querySelector(".records-more")!;
  expect(end.getAttribute("data-exhausted")).toBe("false");
  expect(end.querySelector('[role="status"]')).not.toBeNull();
  await act(async () => end.querySelector("button")?.click());
  expect(activity.refetch).toHaveBeenCalledOnce();

  hooks.activity.mockReturnValue(query([result("notes", 10 * DAY + 40)]));
  await render();
  expect(end.getAttribute("data-exhausted")).toBe("true");
  expect(end.querySelector("button")).toBeNull();
});

it("shows newest activity first, with a failed Inference beside its code and a finished one read from its code", async () => {
  hooks.activity.mockReturnValue(query([fired, result("notes", 10 * DAY + 40), codeRun("s2", "survey", 1, 10 * DAY + 20), codeRun("s1", "survey", 0, 10 * DAY + 12), codeRun("f1", "import", 0, 9 * DAY + 5, "failed", null)]));
  const { navigate } = await render();
  const feed = [...container.querySelectorAll(".records-feed > li")];
  expect(feed.map(rowKind)).toEqual(["day", "fact", "fact", "fact", "fact", "day", "fact", "run"]);
  const runs = [...container.querySelectorAll<HTMLButtonElement>(".records-run")];
  expect(runs.map((entry) => entry.querySelector("strong")?.textContent)).toEqual(["Import pages"]);
  const lines = [...container.querySelectorAll(".records-row[data-kind]")];
  expect(lines.flatMap((node) => [...node.querySelectorAll(".records-row-text strong")].map((subject) => subject.textContent))).toEqual(["notes.md", "Release notes", "CodeRun s2 summary", "CodeRun s1 summary"]);
  expect(runs[0]?.querySelector(".recorded-failure")).toBeNull();
  expect(lines.at(-1)?.querySelector(".records-row-end")?.getAttribute("data-tone")).toBe("error");
  await act(async () => runs[0]?.click());
  expect(navigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: "owner", inferenceId: "import" }, "records", { kind: "inference" });
  await act(async () => container.querySelectorAll<HTMLButtonElement>('[data-kind="code_run"]')[1]?.click());
  expect(navigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: "owner", inferenceId: "survey" }, "records", { kind: "code_run", codeRunId: "s1" });
});

it("lists every Inference under its own filter and opens one", async () => {
  hooks.activity.mockReturnValue(query([codeRun("s1", "survey", 0, 10 * DAY + 12)]));
  const { navigate } = await render({ filter: "inferences", range: "all", workItemId: null, eventId: null });
  const runs = [...container.querySelectorAll<HTMLButtonElement>(".records-run")];
  expect(runs.map((entry) => entry.querySelector("strong")?.textContent)).toEqual(["Survey", "Import pages"]);
  await act(async () => runs[0]?.click());
  expect(navigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: "owner", inferenceId: "survey" }, "records", { kind: "inference" });
});

it.each([Locale.EN, Locale.ZH_CN])("folds only adjacent same-day conversation replies and opens each Run in %s", async (locale) => {
  const initial = getLocale();
  setLocale(locale);
  try {
    const reply = (name: string, at: number, produced = false, trigger: "message" | "schedule" = "message"): Item => ({
      associations, kind: "inference_returned", category: "progress", context_id: "owner", message_id: `end-${name}`, source_seq: at, recorded_at: at,
      inference_id: name, inference_title: name, trigger, produced, result_count: produced ? 2 : 0,
      detail: { kind: "inference", context_id: "owner", inference_id: name, observation: "current" },
    });
    hooks.inferences.mockReturnValue({ data: { items: [] } });
    hooks.activity.mockReturnValue(query([
      reply("Latest reply", 10 * DAY + 60), reply("Earlier reply", 10 * DAY + 55),
      reply("Report", 10 * DAY + 50, true), reply("One reply", 10 * DAY + 40),
      reply("Scheduled", 10 * DAY + 35, false, "schedule"),
      reply("Before midnight", 9 * DAY + 60), reply("Older reply", 9 * DAY + 55),
      codeRun("s2", "survey", 1, 9 * DAY + 40), codeRun("s1", "survey", 0, 9 * DAY + 35),
    ]));
    const { navigate, onSelection } = await render();
    const groups = [...container.querySelectorAll<HTMLButtonElement>(".records-row--group")];
    expect(groups).toHaveLength(2);
    expect(container.querySelectorAll('[data-kind="code_run"]')).toHaveLength(2);
    expect(container.querySelectorAll('[data-kind="inference_returned"]')).toHaveLength(3);
    expect(groups[0]?.textContent).toContain(t("personal.records.replyCount", { count: 2 }));
    expect(memberRows()).toHaveLength(0);
    await act(async () => groups[0]?.click());
    expect(memberRows().map(row => row.querySelector(".records-row-text")?.textContent)).toEqual(["Latest reply", "Earlier reply"]);
    await act(async () => memberRows()[1]?.click());
    expect(navigate).toHaveBeenCalledWith({ ...target, inferenceId: "Earlier reply" }, "records", { kind: "inference" });
    const filter = [...container.querySelectorAll<HTMLButtonElement>(".records-type")].find(button => button.textContent === t("personal.records.type.replies"));
    expect(filter?.getAttribute("aria-pressed")).toBe("false");
    await act(async () => filter?.click());
    expect(onSelection).toHaveBeenCalledWith(expect.objectContaining({ filter: "replies" }));
  } finally { setLocale(initial); }
});

it("folds the adjacent firings of one subscription and what each ran into one row", async () => {
  const minute = { kind: "timer", schedule: "every", seconds: 60, max_fires: 1440 } as const;
  const firing = (n: number, at: number, eventId = "minutely"): Item => ({ ...fired, message_id: `fired-${eventId}-${n}`, source_seq: at, recorded_at: at, event_id: eventId, source_kind: "timer", source: minute, action_kind: "code", detail: { ...fired.detail, event_id: eventId, activity_id: `a${n}` } });
  const ran = (n: number, at: number): Item => ({ ...codeRun(`sub-${n}`, "unused", n, at), inference_id: null, origin: "subscription", detail: { kind: "code_run", context_id: "owner", inference_id: null, code_run_id: `sub-${n}`, observation: "current" } });
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  hooks.activity.mockReturnValue(query([
    ...[0, 1, 2].flatMap(n => [firing(n, 10 * DAY + 60 * n), ran(n, 10 * DAY + 60 * n + 1)]),
    codeRun("model", "survey", 3, 10 * DAY + 200),
    firing(9, 10 * DAY + 300, "daily"),
  ]));
  await render();
  const groups = [...container.querySelectorAll<HTMLButtonElement>(".records-row--group")];
  expect(groups).toHaveLength(1);
  expect(groups[0]?.textContent).toContain(t("personal.records.firingCount", { count: 3 }));
  expect(container.querySelectorAll('[data-kind="event_fired"]')).toHaveLength(1);
  expect(container.querySelectorAll('[data-kind="code_run"]')).toHaveLength(1);
  await act(async () => groups[0]?.click());
  expect(memberRows().map(row => row.dataset.kind)).toEqual(["code_run", "event_fired", "code_run", "event_fired", "code_run", "event_fired"]);
});

it("shows the command totals even for one firing in the page", async () => {
  const command = { ...fired, action_kind: "code" as const, command_summary: {
    attempts: 3, skipped: 12, duration_ms: 42000, status: "failed", exit_code: 37,
    fired_at: fired.recorded_at, pause_reason: "consecutive_failures",
  } } satisfies Item;
  hooks.activity.mockReturnValue(query([command]));
  await render();
  const row = container.querySelector('[data-kind="event_fired"]')?.textContent;
  expect(row).toContain("3");
  expect(row).toContain("12");
  expect(row).toContain("42");
  expect(row).toContain(t("events.fireTimeline.outcomeFailed"));
});

it("narrows by a plainly named type and picked dates, starting a new page sequence", async () => {
  hooks.activity.mockReturnValue(query([result("notes", 10 * DAY + 40)]));
  const { onSelection } = await render({ filter: "decisions", range: "all", dates: { from: "2026-11-01", through: "2026-11-02" }, workItemId: null, eventId: null });
  expect(hooks.activity.mock.lastCall?.[2]).toMatchObject({ filter: "decisions", dates: { from: "2026-11-01", through: "2026-11-02" } });
  expect(container.querySelector(".records-filters .briefing-date-trigger")?.textContent).toContain("2026-11-01");
  expect(container.querySelectorAll(".records-run")).toHaveLength(0);
  const types = [...container.querySelectorAll<HTMLButtonElement>(".records-types button")];
  expect(types.map((button) => button.getAttribute("aria-pressed"))).toEqual(["false", "false", "false", "true", "false", "false", "false"]);
  await act(async () => types[2]?.click());
  const dates = { from: "2026-11-01", through: "2026-11-02" };
  expect(resetSelection).toHaveBeenCalledWith({ filter: "code_runs", range: "all", dates, workItemId: null, eventId: null });
  expect(onSelection).toHaveBeenCalledWith({ filter: "code_runs", range: "all", dates, workItemId: null, eventId: null });
  await act(async () => container.querySelector<HTMLButtonElement>(".briefing-date-trigger")?.click());
  await act(async () => [...document.querySelectorAll<HTMLButtonElement>(".briefing-calendar-presets button")].at(-1)?.click());
  expect(onSelection).toHaveBeenLastCalledWith({ filter: "decisions", range: "all", dates: null, workItemId: null, eventId: null });
});

it("asks for older records once when the bottom of the feed comes into view, and says when none is left", async () => {
  hooks.activity.mockReturnValue(query([codeRun("s1", "survey", 0, 10 * DAY + 12)], true));
  await render();
  expect(container.querySelector(".records-more")?.getAttribute("data-exhausted")).toBe("false");
  await act(async () => observed?.([{ isIntersecting: true }]));
  await act(async () => observed?.([{ isIntersecting: true }]));
  expect(nextPage).toHaveBeenCalledOnce();
  hooks.activity.mockReturnValue(query([codeRun("s1", "survey", 0, 10 * DAY + 12)], false));
  await render();
  const end = container.querySelector(".records-more");
  expect(end?.getAttribute("data-exhausted")).toBe("true");
  expect(end?.textContent?.length).toBeGreaterThan(0);
});

it("keeps a Run whose admission precedes the loaded pages for the page that reaches it", async () => {
  hooks.activity.mockReturnValue(query([result("notes", 10 * DAY + 40)], true));
  await render();
  expect([...container.querySelectorAll(".records-run strong")].map((node) => node.textContent)).toEqual([]);
});

it.each(["workspace", "global", "summary"])("offers clearing the filters when an empty %s feed was narrowed", async (scope) => {
  hooks.activity.mockReturnValue(query([]));
  const selection: WorkHistorySelection = { filter: "decisions", range: "today", workItemId: null, eventId: null };
  const onSelection = vi.fn();
  if (scope === "workspace") await act(async () => root.render(<QueryClientProvider client={queryClient}><WorkActivityRecords target={target} selection={selection} onSelection={onSelection} onNavigate={vi.fn()} /></QueryClientProvider>));
  else await act(async () => root.render(<QueryClientProvider client={queryClient}><GlobalActivityRecords groupByOwner={scope === "summary"} selection={selection} onSelection={onSelection} onNavigate={vi.fn()} /></QueryClientProvider>));
  expect(container.querySelectorAll(".surface-empty-state")).toHaveLength(1);
  expect(container.querySelector(".records-more")).toBeNull();
  await act(async () => container.querySelector<HTMLButtonElement>(".surface-empty-state__action button")?.click());
  expect(onSelection).toHaveBeenCalledWith(expect.objectContaining({ range: "all", dates: null }));
});

it.each(["workspace", "global", "summary"])("states an empty %s feed with nothing to clear when no filter narrowed it", async (scope) => {
  hooks.activity.mockReturnValue(query([]));
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  if (scope === "workspace") await render({ filter: "all", range: "all", workItemId: null, eventId: null });
  else await act(async () => root.render(<QueryClientProvider client={queryClient}><GlobalActivityRecords groupByOwner={scope === "summary"} selection={{ filter: scope === "summary" ? "work" : "all", range: "all", workItemId: null, eventId: null, global: true }} onSelection={vi.fn()} onNavigate={vi.fn()} /></QueryClientProvider>));
  expect(container.querySelectorAll(".surface-empty-state")).toHaveLength(1);
  expect(container.querySelector(".surface-empty-state__action")).toBeNull();
});

it.each(["global", "summary"])("shows what the others recorded in the %s feed and names a workspace that cannot open", async (scope) => {
  const activity = query([result("notes", 10 * DAY + 40)]);
  const damaged = { context_id: "finance", parent_context_id: "personal", layer: "workspace", title: "Finance app", unavailable_context_id: "finance", cause: "owner_failed", failure: "store_failed", plugins: [] };
  hooks.activity.mockReturnValue({ ...activity, data: { pages: [{ ...activity.data.pages[0], unavailable: [damaged] }, { ...activity.data.pages[0], unavailable: [damaged] }] } });
  await act(async () => root.render(<QueryClientProvider client={queryClient}><WorkspaceShellStoreProvider><GlobalActivityRecords groupByOwner={scope === "summary"} selection={{ filter: scope === "summary" ? "work" : "all", range: "all", workItemId: null, eventId: null, global: true }} onSelection={vi.fn()} onNavigate={vi.fn()} /></WorkspaceShellStoreProvider></QueryClientProvider>));
  expect(container.querySelectorAll(".context-unavailable-cause")).toHaveLength(1);
  expect(container.querySelector(".context-unavailable-cause")?.textContent).toContain(t("personal.unavailableCause.ownerFailed.store_failed", { workspace: "Finance app" }));
  expect(container.querySelectorAll('[data-kind="result_submission"]')).toHaveLength(1);
});

it("retains execution-only records and their exhausted marker", async () => {
  hooks.activity.mockReturnValue(query([]));
  await render();
  expect([...container.querySelectorAll(".records-run strong")].map(node => node.textContent)).toEqual(["Survey", "Import pages"]);
  const statements = [...container.querySelectorAll(".section-empty-note, .records-more")].map(node => node.textContent).filter(Boolean);
  expect(statements).toEqual([t("personal.records.exhausted")]);
});

it("requests another cursor page when the loaded page has no matching records", async () => {
  hooks.activity.mockReturnValue(query([], true));
  await render({ filter: "decisions", range: "today", workItemId: null, eventId: null });
  expect(container.querySelector(".records-more")?.getAttribute("data-exhausted")).toBe("false");
  await act(async () => observed?.([{ isIntersecting: true }]));
  expect(nextPage).toHaveBeenCalledOnce();
});

it("retains pagination loading and failure feedback before any matching records arrive", async () => {
  hooks.activity.mockReturnValue({ ...query([], true), isFetchingNextPage: true });
  const selection: WorkHistorySelection = { filter: "decisions", range: "today", workItemId: null, eventId: null };
  await render(selection);
  expect(container.querySelector(".records-more")?.textContent).toBe(t("personal.records.loadingOlder"));
  hooks.activity.mockReturnValue({ ...query([], true), isFetchNextPageError: true, error: new Error("Older records unavailable") });
  await render(selection);
  expect(container.querySelector(".records-more .failure-note")).not.toBeNull();
});

it("retains loaded activity and its retry action when a refresh fails", async () => {
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  hooks.activity.mockReturnValue({ ...query([result("retained", 100)]), isError: true, error: new Error("Refresh unavailable") });
  await render();
  expect(container.querySelectorAll(".records-entry")).toHaveLength(1);
  expect(container.querySelector(".records-row[data-kind]")?.textContent).toContain("Release notes");
  expect([...container.querySelectorAll("button")].find(button => button.textContent === t("personal.retry"))).toBeDefined();
});

it("states each CodeRun by its place in the Context conversation across executions", async () => {
  hooks.activity.mockReturnValue(query([codeRun("later", "survey", 42, 10 * DAY + 20), codeRun("earlier", "import", 41, 9 * DAY + 5)]));
  await render();
  expect([...container.querySelectorAll(".records-row[data-kind] .records-row-text")].map((node) => node.firstChild?.textContent)).toEqual([43, 42].map((number) => t("personal.codeRunNumber", { number })));
});

it("opens newest activity at the top, preserves older reading through updates, and jumps only on explicit request", async () => {
  container.className = "product-page";
  let height = 1000;
  Object.defineProperties(container, { scrollHeight: { configurable: true, get: () => height }, clientHeight: { configurable: true, value: 300 } });
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  hooks.activity.mockReturnValue(query([result("one", 100), result("two", 200)]));
  const originalRect = HTMLElement.prototype.getBoundingClientRect;
  HTMLElement.prototype.getBoundingClientRect = function () {
    const index = [...container.querySelectorAll("[data-record-key]")].indexOf(this);
    const top = index < 0 ? 0 : 100 + index * 80 - container.scrollTop;
    return { x: 0, y: top, top, bottom: top + 80, left: 0, right: 100, width: 100, height: 80, toJSON() {} };
  };
  try {
    await render();
    expect(container.scrollTop).toBe(0);
    await act(async () => { container.scrollTop = 120; container.dispatchEvent(new Event("scroll")); });
    const anchor = [...container.querySelectorAll<HTMLElement>("[data-record-key]")][1]!;
    const offset = anchor.getBoundingClientRect().top;
    height += 80;
    hooks.activity.mockReturnValue(query([result("three", 300), result("one", 100), result("two", 200)]));
    await render();
    expect(anchor.getBoundingClientRect().top).toBe(offset);
    expect(container.querySelector(".records-latest-count")?.textContent).toBe("1");
    height += 80;
    const withOlder = query([result("three", 300), result("one", 100), result("two", 200)]);
    withOlder.data.pages.push({ ...withOlder.data.pages[0]!, items: [result("older", 50)] });
    hooks.activity.mockReturnValue(withOlder);
    await render();
    expect(anchor.getBoundingClientRect().top).toBe(offset);
    expect(container.querySelector(".records-latest-count")?.textContent).toBe("1");
    await act(async () => container.querySelector<HTMLButtonElement>(".records-latest-button")?.click());
    expect(container.scrollTop).toBe(0);
    expect(container.querySelector(".records-latest-button")).toBeNull();
    height += 80;
    hooks.activity.mockReturnValue(query([result("four", 400), result("three", 300), result("one", 100), result("two", 200), result("older", 50)]));
    await render();
    expect(container.scrollTop).toBe(0);
  } finally { HTMLElement.prototype.getBoundingClientRect = originalRect; }
});

it("updates a retained CodeRun from a later terminal record without a duplicate outcome row", async () => {
  const active = codeRun("working", "survey", 0, 100, null);
  const outcome = { ...active, kind: "code_run_outcome", message_id: "ended", source_seq: 500, recorded_at: 500, terminal: { message_id: "ended", source_seq: 500, recorded_at: 500, status: "failed" } } satisfies Item;
  hooks.activity.mockReturnValue(query([outcome, active]));
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  await render();
  expect(container.querySelectorAll(".records-entry")).toHaveLength(1);
  expect(container.querySelector(".records-row-end")?.firstChild?.textContent).toBe(t("workbench.codeRun.status.failed"));
});

it("shows the notice of a damaged record without calling it failed", async () => {
  const run = codeRun("told", "survey", 3, 100, "failed", null);
  const told = { ...run, inference_id: null, origin: "subscription", terminal: { ...run.terminal!, unreadable: { kind: "subscription", key: "event:one" } } } satisfies Item;
  hooks.activity.mockReturnValue(query([told]));
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  await render();
  const row = container.querySelector('[data-kind="code_run"]');
  expect(row?.querySelector(".records-row-text")?.textContent).toContain(t("personal.activityLine.triggerDamaged"));
  expect(row?.querySelector(".records-row-note")?.textContent).toContain("event:one");
  expect(row?.textContent).not.toContain(t("workbench.codeRun.status.failed"));
});

it("shows a CodeRun a Host stop interrupted as interrupted, in an Inference that did not fail", async () => {
  const interrupted = { ...codeRun("waiting", "survey", 3, 100, "failed", null), terminal: { message_id: "end-waiting", source_seq: 101, recorded_at: 101, status: "interrupted", error: { summary: "The CodeRun process stopped" } } } satisfies Item;
  const outcome = { ...interrupted, kind: "code_run_outcome", message_id: "end-waiting", source_seq: 101, recorded_at: 101 } satisfies Item;
  const continued = codeRun("fresh", "survey", 4, 200);
  hooks.activity.mockReturnValue(query([continued, outcome, interrupted]));
  hooks.inferences.mockReturnValue({ data: { items: [run("survey", "Survey", 90, "succeeded")] } });
  await render();
  const rows = [...container.querySelectorAll('[data-kind="code_run"]')];
  expect(rows).toHaveLength(2);
  const row = rows.find(entry => entry.querySelector(".records-row-text")?.textContent?.startsWith(t("personal.activityLine.codeRunInterrupted", { number: 4 })));
  expect(row).toBeDefined();
  expect(row?.querySelector(".records-row-note")?.textContent).toBe("The CodeRun process stopped");
  const end = row?.querySelector(".records-row-end");
  expect(end?.firstChild?.textContent).toBe(t("workbench.codeRun.status.interrupted"));
  expect(end?.getAttribute("data-tone")).not.toBe("error");
  expect(container.textContent).not.toContain(t("workbench.codeRun.status.failed"));
  expect(container.querySelector(".records-run .recorded-failure")).toBeNull();
});

/** A page disclosure above the feed, whose toggle moves every row below it. */
function Disclosed({ target: owner }: { target: typeof target }) {
  return <><details className="personal-history-rules"><summary>Rules</summary></details><WorkActivityRecords target={owner} selection={{ filter: "all", range: "all", workItemId: null, eventId: null }} onSelection={vi.fn()} onNavigate={vi.fn()} /></>;
}

it("uses the post-disclosure reading anchor of a disclosure above the feed when new activity arrives", async () => {
  container.className = "product-page";
  Object.defineProperties(container, { scrollHeight: { configurable: true, value: 1500 }, clientHeight: { configurable: true, value: 300 } });
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  hooks.activity.mockReturnValue(query([result("two", 200), result("one", 100)]));
  const originalRect = HTMLElement.prototype.getBoundingClientRect;
  HTMLElement.prototype.getBoundingClientRect = function () {
    const rows = [...container.querySelectorAll("[data-record-key]")];
    const index = rows.indexOf(this);
    const expansion = container.querySelector<HTMLDetailsElement>(".personal-history-rules")?.open ? 160 : 0;
    const top = this === container ? 0 : index >= 0 ? 200 + expansion + index * 80 - container.scrollTop : 120 - container.scrollTop;
    return new DOMRect(0, top, 300, 80);
  };
  const show = () => act(async () => root.render(<QueryClientProvider client={queryClient}><Disclosed target={target} /></QueryClientProvider>));
  try {
    await show();
    await act(async () => { container.scrollTop = 60; container.dispatchEvent(new Event("scroll")); });
    const anchor = container.querySelector<HTMLElement>("[data-record-key]")!;
    const disclosure = container.querySelector<HTMLDetailsElement>(".personal-history-rules")!;
    await act(async () => { disclosure.querySelector<HTMLElement>("summary")?.click(); disclosure.dispatchEvent(new Event("toggle")); });
    const expandedOffset = anchor.getBoundingClientRect().top;
    hooks.activity.mockReturnValue(query([result("three", 300), result("two", 200), result("one", 100)]));
    await show();
    expect(anchor.getBoundingClientRect().top).toBe(expandedOffset);
    expect(container.scrollTop).toBe(140);
  } finally { HTMLElement.prototype.getBoundingClientRect = originalRect; }
});

it("does not let a queued disclosure sample above the feed replace another owner's reading anchor", async () => {
  container.className = "product-page";
  Object.defineProperties(container, { scrollHeight: { configurable: true, value: 1800 }, clientHeight: { configurable: true, value: 300 } });
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  const other = { ...target, contextId: "other" };
  const owned = (id: string, at: number) => {
    const item = result(id, at);
    return { ...item, context_id: other.contextId, detail: { ...item.detail, context_id: other.contextId } };
  };
  hooks.activity.mockReturnValue(query([result("old", 100)]));
  const originalRect = HTMLElement.prototype.getBoundingClientRect;
  HTMLElement.prototype.getBoundingClientRect = function () {
    const index = [...container.querySelectorAll("[data-record-key]")].indexOf(this);
    const expansion = container.querySelector<HTMLDetailsElement>(".personal-history-rules")?.open ? 160 : 0;
    const top = this === container ? 0 : index >= 0 ? 200 + expansion + index * 80 - container.scrollTop : 120 - container.scrollTop;
    return new DOMRect(0, top, 300, 80);
  };
  try {
    await act(async () => root.render(<QueryClientProvider client={queryClient}><Disclosed target={target} /></QueryClientProvider>));
    await act(async () => {
      const disclosure = container.querySelector<HTMLDetailsElement>(".personal-history-rules")!;
      disclosure.dispatchEvent(new Event("toggle"));
      hooks.activity.mockReturnValue(query([owned("two", 200), owned("one", 100)]));
      flushSync(() => root.render(<QueryClientProvider client={queryClient}><Disclosed target={other} /></QueryClientProvider>));
      container.scrollTop = 60;
      container.dispatchEvent(new Event("scroll"));
    });
    const anchor = container.querySelector<HTMLElement>("[data-record-key]")!;
    const offset = anchor.getBoundingClientRect().top;
    hooks.activity.mockReturnValue(query([owned("three", 300), owned("two", 200), owned("one", 100)]));
    await act(async () => root.render(<QueryClientProvider client={queryClient}><Disclosed target={other} /></QueryClientProvider>));
    expect(anchor.getBoundingClientRect().top).toBe(offset);
    expect(container.scrollTop).toBe(140);
  } finally { HTMLElement.prototype.getBoundingClientRect = originalRect; }
});

it("names the decided request from the response alone, whether or not its request is loaded", async () => {
  const request: Extract<Item, { kind: "interaction_request" }> = { associations, kind: "interaction_request", possibly_delivered: false, category: "decisions", context_id: "owner", channel_id: "operator", message_id: "request", source_seq: 1, recorded_at: 1, title: "Approve the purchase", request_kind: "confirmation", permissions: [], current_handling: null, detail: { kind: "channel_message", context_id: "owner", channel_id: "operator", message_id: "request", observation: "current" } };
  const response: Extract<Item, { kind: "interaction_response" }> = { associations, kind: "interaction_response", answered_by_policy: false, category: "decisions", context_id: "owner", channel_id: "operator", message_id: "reply", request_message_id: "request", request_title: "Approve the purchase", request_permissions: [], recorded_at: 2, source_seq: 2, summary: { intent: "confirmation", confirmed: false }, detail: { ...request.detail, message_id: "reply" } };
  const network: PermissionRequestOutput = { boundaries: [], requirements: [{ object: { kind: "network_endpoint", instance_id: "instance", namespace: "host", host: "example.com", port: 443 }, level: "read" }], reason: "Check the service" };
  const approval: Extract<Item, { kind: "interaction_response" }> = { ...response, message_id: "allowed", request_title: null, request_permissions: [network], summary: { intent: "approval", decision: "approve" }, detail: { ...request.detail, message_id: "allowed" } };
  const navigate = vi.fn();
  const { ActivityFeed } = await import("./WorkActivityRecords");
  const show = async (items: readonly Item[]) => { await act(async () => root.render(<QueryClientProvider client={queryClient}><ActivityFeed items={items} connectionId="remote" onNavigate={navigate} /></QueryClientProvider>)); return [...container.querySelectorAll<HTMLButtonElement>(".records-row[data-kind]")]; };
  const alone = (await show([response]))[0]?.textContent;
  expect(alone).toContain("Approve the purchase");
  expect((await show([request, response])).find(row => row.textContent?.includes(t("personal.activityLine.answeredNo")))?.textContent).toBe(alone);
  const [allowed] = await show([approval]);
  expect(allowed?.querySelector(".records-row-text strong")?.textContent).toBe(`example.com:443 · ${t("personal.permissionNetworkNamespace.host")}`);
  expect(allowed?.querySelector(".records-row-note")).toBeNull();
  const technical = allowed?.parentElement?.querySelector<HTMLButtonElement>(".records-detail-button");
  expect(technical?.getAttribute("aria-label")).toBeTruthy();
  await act(async () => technical?.click());
  expect(allowed?.parentElement?.querySelector(".activity-technical")?.hasAttribute("hidden")).toBe(false);
  expect(allowed?.parentElement?.querySelector(".activity-recorded-details")?.textContent).toContain("Check the service");
  await act(async () => allowed?.click());
  expect(navigate).toHaveBeenCalledWith(target, "conversation", { kind: "message", channelId: "operator", messageId: "allowed" });
});

it.each(["Approval", "Confirmation"])("projects the system title %s and execution names through the selected locale", async title => {
  setLocale(Locale.ZH_CN);
  const request: Extract<Item,{kind:"interaction_request"}> = {associations,kind: "interaction_request", possibly_delivered: false, category: "decisions",context_id:"owner",channel_id:"operator",message_id:"request",source_seq:1,recorded_at:1,title,request_kind:"approval",permissions:[],current_handling:null,detail:{kind:"channel_message",context_id:"owner",channel_id:"operator",message_id:"request",observation:"current"}};
  hooks.activity.mockReturnValue(query([request]));
  hooks.inferences.mockReturnValue({data:{items:[run("approval","Approval",1,"succeeded"),run("confirmation","Confirmation",2,"succeeded")]}});
  try {
    await render();
    expect([...container.querySelectorAll(".records-run strong")].map(node=>node.textContent)).toEqual([t("chat.interactionCards.confirmationRequestBadge"),t("chat.interactionCards.approvalRequestBadge")]);
    expect(container.querySelector(".records-row[data-kind] .records-row-text strong")?.textContent).toBe(t(title === "Confirmation" ? "chat.interactionCards.confirmationRequestBadge" : "chat.interactionCards.approvalRequestBadge"));
  } finally {setLocale(Locale.EN);}
});

it("groups daily activity by canonical owner, loads older pages and opens exact result evidence", async () => {
  const other = { ...result("other-result", 10 * DAY + 50), context_id: "other", detail: { kind: "result", context_id: "other", result_id: "other-result", observation: "current" } } satisfies Item;
  hooks.activity.mockReturnValue(query([result("notes", 10 * DAY + 40), other], true));
  const navigate = vi.fn();
  container.className = "product-page";
  Object.defineProperty(container, "scrollHeight", { configurable: true, value: 1200 });
  await act(async () => root.render(<QueryClientProvider client={queryClient}><GlobalActivityRecords groupByOwner selection={{ filter: "work", range: "all", workItemId: null, eventId: null }} onSelection={vi.fn()} onNavigate={navigate} /></QueryClientProvider>));
  expect(container.scrollTop).toBe(0);
  expect([...container.querySelectorAll(".personal-daily-change-group header strong")].map(node => node.textContent)).toEqual([t("personal.unknownWorkSource"), t("personal.unknownWorkSource")]);
  const groups = container.querySelectorAll(".personal-daily-change-group");
  await act(async () => groups[0]?.querySelector<HTMLButtonElement>(".records-row[data-kind]")?.click());
  expect(navigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: "other", inferenceId: null }, "progress", { kind: "submission", submissionId: "other-result" });
  await act(async () => groups[0]?.querySelectorAll<HTMLButtonElement>("header button")[1]?.click());
  expect(navigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: "other", inferenceId: null }, "records");
  const requestOlder = observed;
  expect(requestOlder).not.toBeNull();
  await act(async () => requestOlder?.([{ isIntersecting: true }]));
  expect(nextPage).toHaveBeenCalledOnce();
});

it("summarizes the newest four work categories and keeps their heads when older pages arrive", async () => {
  const request: Extract<Item, { kind: "interaction_request" }> = { associations, kind: "interaction_request", possibly_delivered: false, category: "decisions", context_id: "owner", channel_id: "operator", message_id: "request", source_seq: 20, recorded_at: 20, title: "Approve the purchase", request_kind: "confirmation", permissions: [], current_handling: null, detail: { kind: "channel_message", context_id: "owner", channel_id: "operator", message_id: "request", observation: "current" } };
  const response: Extract<Item, { kind: "interaction_response" }> = { associations, kind: "interaction_response", answered_by_policy: false, category: "decisions", context_id: "owner", channel_id: "operator", message_id: "reply", request_message_id: "request", request_title: "Approve the purchase", request_permissions: [], recorded_at: 30, source_seq: 30, summary: { intent: "confirmation", confirmed: true }, detail: { ...request.detail, message_id: "reply" } };
  const progress = (at: number): Extract<Item, { kind: "work_change" }> => ({ associations, kind: "work_change", category: "progress", context_id: "owner", message_id: "progress-" + at, source_seq: at, recorded_at: at, message_name: "work.updated", work_item_ids: ["plan"], goal: "Progress " + at, prerequisite_goal: null, detail: { kind: "raw_message", context_id: "owner", message_id: "progress-" + at, observation: "current" } });
  const heads = [result("new-result", 40), request, codeRun("exception", "execution", 0, 50, "failed"), progress(35), response, fired, codeRun("completed", "execution", 1, 60)];
  hooks.activity.mockReturnValue(query(heads, true));
  const navigate = vi.fn();
  const show = async () => { await act(async () => root.render(<QueryClientProvider client={queryClient}><GlobalActivityRecords groupByOwner selection={{ filter: "work", range: "all", workItemId: null, eventId: null }} onSelection={vi.fn()} onNavigate={navigate} /></QueryClientProvider>)); };
  await show();
  const summaries = () => [...container.querySelectorAll(".records-entry")].map(node => node.getAttribute("data-record-key"));
  const selected = summaries();
  expect(selected).toEqual([JSON.stringify(["owner", "start-exception"]), JSON.stringify(["owner", "new-result"]), JSON.stringify(["owner", "progress-35"]), JSON.stringify(["owner", "reply"])]);
  const responseRow = [...container.querySelectorAll<HTMLButtonElement>(".records-row[data-kind]")].find(node => node.textContent?.includes("Approve the purchase"));
  expect(responseRow).toBeDefined();
  await act(async () => responseRow?.click());
  expect(navigate).toHaveBeenLastCalledWith(target, "conversation", { kind: "message", channelId: "operator", messageId: "reply" });
  hooks.activity.mockReturnValue(query([result("older-result", 10), progress(15), codeRun("old-error", "older-execution", 0, 5, "failed"), ...heads], false));
  await show();
  expect(summaries()).toEqual(selected);
});


it("opens a cancellation note with its recorded time and retains the linked plan target", async () => {
  const note = "The source export could not be reconciled.\n\n" + "The unmatched line has no supplier reference. ".repeat(12) + "Final recorded detail.";
  const cancelled = { associations, kind: "work_change", category: "progress", context_id: "owner", message_id: "cancel-note", source_seq: 71, recorded_at: 10 * DAY + 70, message_name: "work.cancelled", work_item_ids: ["cancelled-work"], goal: "Compare supplier lines", cancellation_outcome: "failed", note, detail: { kind: "raw_message", context_id: "owner", message_id: "cancel-note", observation: "current" } } satisfies Item;
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  hooks.activity.mockReturnValue(query([cancelled, { ...cancelled, message_id: "ordinary", source_seq: 69, recorded_at: 10 * DAY + 60, message_name: "work.started", note: null }]));
  const { navigate } = await render();
  await act(async () => container.querySelector<HTMLButtonElement>('.records-row[data-kind="work_change"]')?.click());
  const dialog = document.querySelector('[role="dialog"]');
  expect(dialog).not.toBeNull();
  expect(dialog?.textContent).toContain(note);
  expect(dialog?.querySelector("time")?.getAttribute("datetime")).toBe(new Date(cancelled.recorded_at * 1000).toISOString());
  expect(navigate).not.toHaveBeenCalled();
  const related = [...dialog!.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === t("personal.openRelatedPlan"));
  await act(async () => related?.click());
  expect(navigate).toHaveBeenLastCalledWith(target, "progress", { kind: "work_item", workItemId: "cancelled-work" });
  expect(document.querySelector('[role="dialog"]')).toBeNull();
  const ordinary = container.querySelectorAll<HTMLButtonElement>('.records-row[data-kind="work_change"]')[1];
  expect(ordinary?.hasAttribute("aria-haspopup")).toBe(false);
  await act(async () => ordinary?.click());
  expect(navigate).toHaveBeenCalledTimes(2);
  expect(document.querySelector('[role="dialog"]')).toBeNull();
});

it("states the exception of a CodeRun whose failure names no category", async () => {
  const failed = { ...codeRun("failure", "survey", 3, 100, "failed", null), terminal: { message_id: "end-failure", source_seq: 101, recorded_at: 101, status: "failed", error: { category: null, summary: "KeyError: 'south'", exception_type: "KeyError" } } } as Item;
  hooks.activity.mockReturnValue(query([failed]));
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  await render();
  expect(container.querySelector('[data-kind="code_run"] .records-row-note')?.textContent).toContain("KeyError");
});

it("lists an Inference that submitted nothing once", async () => {
  const returned = { associations, kind: "inference_returned", category: "progress", context_id: "owner", message_id: "survey-end", source_seq: 60, recorded_at: 10 * DAY + 60, inference_id: "survey", inference_title: "Survey", trigger: "message", produced: false, result_count: 0, detail: { kind: "inference", context_id: "owner", inference_id: "survey", observation: "current" } } as Item;
  hooks.activity.mockReturnValue(query([returned]));
  hooks.inferences.mockReturnValue({ data: { items: [run("survey", "Survey", 10 * DAY + 10, "succeeded")] } });
  await render();
  expect([...container.querySelectorAll(".records-row")].map(row => row.querySelector("strong")?.textContent)).toEqual(["Survey"]);
});

it.each([Locale.EN, Locale.ZH_CN])("presents failure evidence independently of the Agent note in %s", async (locale) => {
  setLocale(locale);
  const note = "Setup verification succeeded.";
  const failed = { ...codeRun("failure", "survey", 3, 100, "failed", note), terminal: { message_id: "end-failure", source_seq: 101, recorded_at: 101, status: "failed", error: { category: "execution_failed", summary: "ValueError: verification_probe", location: "agent_code:2" } } } satisfies Item;
  hooks.activity.mockReturnValue(query([failed]));
  hooks.inferences.mockReturnValue({ data: { items: [] } });
  await render();
  const row = container.querySelector('[data-kind="code_run"]')!;
  expect(row.querySelector('.records-row-note')?.textContent?.trim().length).toBeGreaterThan(0);
  expect(row.textContent).not.toContain(note);
  const navigate = vi.fn();
  await act(async () => root.render(<QueryClientProvider client={queryClient}><WorkActivityRecords target={target} selection={{ filter: "all", range: "all", workItemId: null, eventId: null }} onSelection={vi.fn()} onNavigate={navigate} /></QueryClientProvider>));
  await act(async () => container.querySelector<HTMLButtonElement>('[data-kind="code_run"]')?.click());
  expect(navigate).toHaveBeenCalledWith(expect.objectContaining({ contextId: "owner", inferenceId: "survey" }), "records", { kind: "code_run", codeRunId: "failure" });
});

it.each([Locale.EN, Locale.ZH_CN])("summarizes a failed session with a localized cause and opens its evidence in %s", async (locale) => {
  setLocale(locale);
  try {
    const diagnostic = "run-no-progress: repeated empty decisions";
    hooks.inferences.mockReturnValue({ data: { items: [{ ...run("failed-probe", "Review downloads", 10 * DAY, "failed", diagnostic), failure_cause: "limit_reached" }] } });
    hooks.activity.mockReturnValue(query([]));
    const { navigate } = await render();
    const row = container.querySelector<HTMLButtonElement>(".records-run")!;
    expect(row.querySelectorAll(".records-row-note")).toHaveLength(2);
    expect(row.querySelector(".recorded-failure")).toBeNull();
    expect(row.textContent).not.toContain(diagnostic);
    await act(async () => row.click());
    expect(navigate).toHaveBeenCalledWith({ ...target, inferenceId: "failed-probe" }, "records", { kind: "inference" });
  } finally { setLocale(Locale.EN); }
});

it.each([Locale.EN, Locale.ZH_CN])("states CodeRun and session durations in the shared whole format of %s", async (locale) => {
  const initial = getLocale();
  setLocale(locale);
  try {
    const timed = (id: string, index: number, at: number, seconds: number): Item => {
      const item = codeRun(id, "survey", index, at);
      return { ...item, terminal: { ...item.terminal!, recorded_at: at + seconds } };
    };
    hooks.inferences.mockReturnValue({ data: { items: [{ ...run("reply", "Reply", 10 * DAY, "succeeded"), settled_at: 10 * DAY + 452 }] } });
    hooks.activity.mockReturnValue(query([timed("long", 2, 10 * DAY + 300, 135), timed("short", 1, 10 * DAY + 20, 7.6), timed("brief", 0, 10 * DAY + 10, 0.3)]));
    await render();
    await vi.waitFor(() => expect(container.querySelectorAll('[data-kind="code_run"]')).toHaveLength(3), untilObserved);
    const codeRuns = [...container.querySelectorAll('[data-kind="code_run"] .records-row-end')].map(node => node.textContent ?? "");
    expect(codeRuns).toHaveLength(3);
    expectSharedSpan(codeRuns[0] ?? "", 135);
    expectSharedSpan(codeRuns[1] ?? "", 7.6);
    expectSharedSpan(codeRuns[2] ?? "", 0.3);
    expectSharedSpan(container.querySelector(".records-run .records-run-state")?.textContent ?? "", 452);
  } finally { setLocale(initial); }
});

it("says how many inferences a damaged record leaves out", async () => {
  hooks.activity.mockReturnValue(query([]));
  const selection: WorkHistorySelection = { filter: "inferences", range: "all", workItemId: null, eventId: null };
  const said = t("personal.records.unreadableRuns", { count: 1 });
  const show = async (unreadable: readonly { kind: string; key: string }[]) => {
    hooks.inferences.mockReturnValue({ data: { items: [run("survey", "Survey", 10 * DAY, "succeeded")], unreadable } });
    await act(async () => root.render(<QueryClientProvider client={queryClient}><WorkActivityRecords target={target} selection={selection} onSelection={vi.fn()} onNavigate={vi.fn()} /></QueryClientProvider>));
  };
  await show([{ kind: "inference", key: "lost" }]);
  expect(container.textContent).toContain(said);
  await show([]);
  expect(container.textContent).not.toContain(said);
});
