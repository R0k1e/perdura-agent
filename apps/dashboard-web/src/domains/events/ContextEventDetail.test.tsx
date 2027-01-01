// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { ContextEventDetail } from "./ContextEventDetail";

vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: createApiClient("https://events") }) }));
afterEach(() => vi.unstubAllGlobals());

it.each([null, "actual-fire", "source-rejected"])("opens exact event evidence and links to its scoped timeline (%s)", async (activityId) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const target = { connectionId: "remote", contextId: "owner", inferenceId: null };
  const rule = { owner_context_id: "owner", event_id: "timer", origin: "agent", registered_at: 100, status: "exhausted", source_runtime: "unavailable", fire_count: 1, last_fired_at: 1786000000, next_fire_at: null, action: null, notify: "on_failure", source: { kind: "timer", schedule: "every", seconds: 60, max_fires: 2 } };
  const activity = [
    { activity_id: "actual-fire", event_id: "timer", kind: "fired", occurred_at: 1786000000, occurrence: { kind: "timer", schedule_id: "schedule", fire_ordinal: 1, fired_at: 1786000000 }, execution: { kind: "wake", owner_context_id: "owner" }, outcome: null },
    { activity_id: "source-rejected", event_id: "timer", kind: "source_rejected", occurred_at: 1786000001, occurrence: { kind: "timer", schedule_id: "schedule", fire_ordinal: 2, fired_at: 1786000001 }, rejection: "Source admission refused" },
  ];
  const requests: string[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input); requests.push(url);
    return Response.json(url.includes("/activity") ? activity : [rule]);
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const app = document.createElement("div"); const background = document.createElement("div"); const container = document.createElement("div"); container.id = "dialog-layer-root"; app.append(background, container); document.body.append(app); const root = createRoot(background);
  const navigate = vi.fn();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextEventDetail target={target} eventId="timer" activityId={activityId} onNavigate={navigate} onClose={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain(t("events.action.wakeHeadline")), untilObserved); });
    const status = container.querySelector(".personal-event-status")?.textContent ?? "";
    expect(status).toContain(t("events.subscriptionStatus.exhausted"));
    expect(status).not.toContain(t("personal.sourceRuntime.unavailable"));
    expect(container.querySelector(".personal-event-source")).toBeNull();
    expect(container.querySelector("h2")?.textContent).toBe(t("events.sourceKind.timer"));
    const buttons = [...container.querySelectorAll<HTMLButtonElement>("button")];
    expect(buttons.some((button) => button.textContent === t("events.row.stopTrigger"))).toBe(false);
    await act(async () => buttons.find((button) => button.textContent === t("events.row.viewRecords"))?.click());
    expect(navigate).toHaveBeenLastCalledWith(target, "records", { kind: "history", filter: "events", range: "all", workItemId: null, eventId: "timer" });
    if (activityId === null) {
      expect(container.querySelectorAll(".ev-fire")).toHaveLength(0);
      expect(container.textContent).toContain(t("personal.eventFireCount", { count: 1 }));
      expect(requests.some((url) => url.includes("/activity"))).toBe(false);
      return;
    }
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll(".ev-fire")).toHaveLength(1), untilObserved); });
    const outcome = activityId === "actual-fire" ? t("events.fireTimeline.outcomeUnsettled") : t("events.fireTimeline.outcomeRejected");
    expect([...container.querySelectorAll(".ev-outcome")].map((item) => item.textContent)).toEqual([outcome]);
    if (activityId === "source-rejected") expect(container.textContent).toContain("Source admission refused");
    if (activityId === "actual-fire") expect(container.textContent).toContain(t("events.fireTimeline.agentWoken"));
    expect(requests).toContain("https://events/ui-api/v1/contexts/owner/events/activity?event_id=timer");
  } finally { await act(async () => root.unmount()); client.clear(); app.remove(); }
});

it("keeps one long action, exact seconds, and a failed source on an exhausted rule", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const action = `async def review_quotes(event):\n${"    keep_recorded_price()\n".repeat(20)}`;
  const rule = { owner_context_id: "owner", event_id: "timer", origin: "agent", name: "Morning export", command_summary: { attempts: 3, skipped: 12, pause_reason: null, duration_ms: 42000, status: "failed", exit_code: 37, fired_at: 1786000000 }, registered_at: 100, status: "exhausted", source_runtime: "failed", fire_count: 1, next_fire_at: null, last_fired_at: 1786000000, action: { name: "review_quotes", code: action }, notify: "on_failure", source: { kind: "timer", schedule: "every", seconds: 86400, max_fires: 2 } };
  const requests: string[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input); requests.push(url);
    return Response.json(url.includes("/activity") ? [] : [rule]);
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const app = document.createElement("div"); const background = document.createElement("div"); const container = document.createElement("div"); container.id = "dialog-layer-root"; app.append(background, container); document.body.append(app); const root = createRoot(background);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextEventDetail target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} eventId="timer" activityId={null} onNavigate={vi.fn()} onClose={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector("p.personal-event-action")?.textContent).toBe(action), untilObserved); });
    const body = container.querySelector("p.personal-event-action");
    expect(container.querySelector("pre")).toBeNull();
    expect(body?.classList.contains("personal-event-program")).toBe(true);
    expect(container.textContent?.split(action)).toHaveLength(2);
    expect(body?.closest(".personal-event-configuration")).not.toBeNull();
    const toggle = [...container.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent === t("events.detail.fullAction"));
    expect(toggle?.getAttribute("aria-expanded")).toBe("false");
    expect(body?.hasAttribute("data-expanded")).toBe(false);
    await act(async () => toggle?.click());
    expect(toggle?.getAttribute("aria-expanded")).toBe("true");
    expect(toggle?.textContent).toBe(t("events.detail.collapseAction"));
    expect(container.querySelector("p.personal-event-action")?.hasAttribute("data-expanded")).toBe(true);
    expect(container.textContent?.split(action)).toHaveLength(2);
    expect(container.querySelector("h2")?.textContent).toBe("Morning export");
    expect(container.querySelector(".personal-event-status")?.textContent).toContain(t("events.subscriptionStatus.exhausted"));
    expect(container.querySelector(".personal-event-failure")?.textContent).toBe(t("personal.sourceRuntime.failed"));
    expect(container.querySelector(".personal-event-failure")?.textContent).not.toBe(t("events.fireTimeline.outcomeFailed"));
    expect(container.textContent).toContain(t("events.source.fireLimitLabel"));
    expect(container.textContent).toContain("86400");
    expect(container.querySelector(".personal-event-last-run")?.textContent).toContain("37");
    expect(container.querySelectorAll(".ev-fire")).toHaveLength(0);
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".event-recent-runs-section")?.textContent).toContain(t("events.recentRuns.empty")), untilObserved); });
    expect([...container.querySelectorAll("button")].some((button) => button.textContent === t("events.row.stopTrigger"))).toBe(false);
  } finally { await act(async () => root.unmount()); client.clear(); app.remove(); }
});

it("shows a selected code failure and an active source that is not ready", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const program = `async def review_quotes(event):\n${"    keep_recorded_price()\n".repeat(20)}`;
  const error = "The comparison stopped before a price was written.";
  const rule = { owner_context_id: "owner", event_id: "timer", origin: "agent", name: "长指令失败", registered_at: 100, status: "active", source_runtime: "starting", fire_count: 1, next_fire_at: 1786000120, last_fired_at: 1786000000, action: { name: "review_quotes_now", code: program }, notify: "always", source: { kind: "timer", schedule: "every", seconds: 3600, max_fires: 8 } };
  const activity = [{ activity_id: "failed-1", event_id: "timer", kind: "fired", occurred_at: 1786000000, occurrence: { kind: "timer", schedule_id: "schedule", fire_ordinal: 1, fired_at: 1786000000 }, execution: { kind: "code", phase: "settled", error }, outcome: "failed" }];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => Response.json(String(input).includes("/activity") ? activity : [rule]))));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const app = document.createElement("div"); const background = document.createElement("div"); const container = document.createElement("div"); container.id = "dialog-layer-root"; container.style.width = "280px"; app.append(background, container); document.body.append(app); const root = createRoot(background);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextEventDetail target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} eventId="timer" activityId="failed-1" onNavigate={vi.fn()} onClose={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".ev-fire-text")?.textContent).toBe(t("events.fireTimeline.codeFailed", { error })), untilObserved); });
    const body = container.querySelector("p.personal-event-action");
    expect(body?.classList.contains("personal-event-program")).toBe(true);
    expect(body?.textContent).toBe(program);
    expect(container.textContent?.split(program)).toHaveLength(2);
    expect(container.textContent?.split("review_quotes_now")).toHaveLength(2);
    expect(container.textContent).toContain(t("events.notify.always"));
    expect(container.querySelector("pre.personal-event-action")).toBeNull();
    expect(body?.closest(".personal-event-configuration")).not.toBeNull();
    expect(container.querySelector(".personal-event-source")?.textContent).toBe(t("personal.sourceRuntime.starting"));
    expect(container.querySelector(".personal-event-failure")).toBeNull();
    expect(container.querySelector(".ev-outcome")?.textContent).toBe(t("events.fireTimeline.outcomeFailed"));
  } finally { await act(async () => root.unmount()); client.clear(); app.remove(); }
});

it("lists a paused function's recent runs with how each ended and the first line of its error", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const rule = { owner_context_id: "owner", event_id: "check", origin: "agent", name: "Inbox check", registered_at: 100, status: "paused", source_runtime: "ready", fire_count: 3, next_fire_at: null, last_fired_at: 1786000300, action: { name: "check_inbox", code: "async def check_inbox(event):\n    pass" }, notify: "on_failure", source: { kind: "timer", schedule: "every", seconds: 900, max_fires: 96 } };
  const fire = (id: string, at: number, execution: object, outcome: string | null) => ({ activity_id: id, event_id: "check", kind: "fired", occurred_at: at, occurrence: { kind: "timer", schedule_id: "schedule", fire_ordinal: 1, fired_at: at }, execution: { kind: "code", ...execution }, outcome });
  const activity = [
    fire("ok", 1786000000, { phase: "settled", error: null }, "succeeded"),
    fire("timed", 1786000100, { phase: "settled", error: "The function ran out of time.\nIt was stopped after 60 seconds." }, "timed_out"),
    fire("failed", 1786000300, { phase: "settled", error: "PermissionError: 00_Inbox" }, "failed"),
  ];
  const requests: string[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => { const url = String(input); requests.push(url); return Response.json(url.includes("/activity") ? activity : [rule]); })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const app = document.createElement("div"); const background = document.createElement("div"); const container = document.createElement("div"); container.id = "dialog-layer-root"; app.append(background, container); document.body.append(app); const root = createRoot(background);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><ContextEventDetail target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} eventId="check" activityId={null} onNavigate={vi.fn()} onClose={vi.fn()} /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll(".event-recent-run")).toHaveLength(3), untilObserved); });
    const runs = [...container.querySelectorAll<HTMLElement>(".event-recent-run")];
    expect(runs.map((run) => run.dataset.outcome)).toEqual(["failed", "failed", "succeeded"]);
    expect(runs.map((run) => run.querySelector(".ev-outcome")?.textContent)).toEqual([t("events.fireTimeline.outcomeFailed"), t("events.fireTimeline.outcomeFailed"), t("events.fireTimeline.outcomeSucceeded")]);
    expect(runs.map((run) => run.querySelector(".event-recent-run-line")?.textContent ?? null)).toEqual(["PermissionError: 00_Inbox", "The function ran out of time.", null]);
    expect(requests).toContain("https://events/ui-api/v1/contexts/owner/events/activity?event_id=check&limit=50");
    expect([...container.querySelectorAll("button")].some((button) => button.textContent === t("events.row.stopTrigger"))).toBe(true);
  } finally { await act(async () => root.unmount()); client.clear(); app.remove(); }
});

it("names a damaged function and keeps a damaged run in its place", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const rule = { owner_context_id: "owner", event_id: "check", origin: "agent", name: "Inbox check", registered_at: 100, status: "paused", source_runtime: "unavailable", fire_count: 3, next_fire_at: null, last_fired_at: 1786000300, action: null, unreadable: { kind: "event_action", key: "lost-function" }, pause_reason: "record_unreadable", notify: "on_failure", source: { kind: "timer", schedule: "every", seconds: 900 } };
  const fire = (id: string, at: number) => ({ activity_id: id, event_id: "check", kind: "fired", occurred_at: at, occurrence: { kind: "timer", schedule_id: "schedule", fire_ordinal: 1, fired_at: at }, execution: { kind: "code", phase: "settled", error: null }, outcome: "succeeded" });
  const activity = [fire("new", 1786000300), { activity_id: "lost-run", event_id: "check", kind: "unreadable", unreadable: { kind: "event_occurrence", key: "lost-run" } }, fire("old", 1786000000)];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => Response.json(String(input).includes("/activity") ? activity : [rule]))));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const app = document.createElement("div"); const background = document.createElement("div"); const container = document.createElement("div"); container.id = "dialog-layer-root"; app.append(background, container); document.body.append(app); const root = createRoot(background);
  const detail = (activityId: string | null) => <QueryClientProvider client={client}><ContextEventDetail target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} eventId="check" activityId={activityId} onNavigate={vi.fn()} onClose={vi.fn()} /></QueryClientProvider>;
  try {
    await act(async () => root.render(detail(null)));
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll(".event-recent-run")).toHaveLength(3), untilObserved); });
    const outcomes = [...container.querySelectorAll<HTMLElement>(".event-recent-run")].map((run) => run.dataset.outcome);
    expect(outcomes).toEqual(["succeeded", "unreadable", "succeeded"]);
    expect(container.textContent).toContain(t("events.action.unreadable", { record: "lost-function" }));
    expect(container.textContent).not.toContain(t("events.action.wakeHeadline"));
    expect(container.textContent).toContain(t("events.pauseReason.record_unreadable"));
    await act(async () => root.render(detail("lost-run")));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".ev-fire-text")?.textContent).toBe(t("events.fireTimeline.unreadable", { record: "lost-run" })), untilObserved); });
  } finally { await act(async () => root.unmount()); client.clear(); app.remove(); }
});
