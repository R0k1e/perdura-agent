// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { ContextTriggersRoute } from "./ContextTriggersRoute";
import { formatInterval, formatTimestamp } from "./eventsFormat";

const rules = vi.hoisted(() => ({ items: [] as unknown[] }));
const progress = vi.hoisted(() => ({ firingsHeldUntil: null as "retry" | "message" | null }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: {} }) }));
vi.mock("./useResumeSubscription", () => ({ useResumeSubscription: () => ({ isPending: false, isError: false, error: null, mutate: vi.fn() }) }));
vi.mock("./eventsQueries", () => ({ useContextEvents: () => ({ isPending: false, isError: false, error: null, data: rules.items }) }));
vi.mock("@/domains/personal/contextQueries", () => ({ useContextProgressQuery: () => ({ data: { firings_held_until: progress.firingsHeldUntil } }) }));

const rule = (event_id: string, status: string, origin = "agent") => ({ owner_context_id: "owner", event_id, origin, registered_at: 1, status, source_runtime: "ready", fire_count: 3, next_fire_at: 1_900_000_000, last_fired_at: 1_800_000_000, action: { kind: "msg", text: `Continue ${event_id}` }, source: { kind: "timer", schedule: "every", seconds: 86_400, max_fires: 5 } });

it("lists the Agent's rules, active first, each opening its existing detail on Triggers", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  rules.items = [rule("old", "cancelled"), rule("watch", "active", "runtime"), rule("daily", "active")];
  const target = { connectionId: "local", contextId: "owner", runId: null };
  const navigate = vi.fn(); const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<ContextTriggersRoute target={target} onNavigate={navigate} />));
  const rows = [...container.querySelectorAll<HTMLElement>(".trigger-rule")];
  expect(rows.map(row => row.dataset.eventId)).toEqual(["daily", "old"]);
  const dailyFacts = rows[0]?.querySelector(".trigger-rule-facts")?.textContent ?? "";
  expect(rows[0]?.querySelector(".trigger-rule-name")?.textContent).toBe(t("events.sourceKind.timer"));
  expect(dailyFacts).toContain(formatInterval(86_400));
  expect(dailyFacts).not.toContain("86400");
  expect(dailyFacts).toContain(t("personal.eventFireCount", { count: 3 }));
  expect(dailyFacts).toContain(t("events.subscriptionStatus.active"));
  expect(dailyFacts).not.toContain("Continue daily");
  expect(dailyFacts).not.toContain(t("personal.eventNeverFired"));
  await act(async () => rows[0]?.querySelector<HTMLButtonElement>(".trigger-rule-details")?.click());
  expect(navigate).toHaveBeenCalledWith(target, "triggers", { kind: "event", eventId: "daily", activityId: null });
  await act(async () => root.unmount());
});

it("uses a recorded name or the source kind, and does not quote the action or pair zero fires with never fired", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  rules.items = [
    { ...rule("named", "active"), name: "Morning export", fire_count: 0, last_fired_at: null, action: { kind: "msg", text: "Do not use this paragraph as the title" } },
    { ...rule("cron", "active"), name: null, fire_count: 2, source_runtime: "ready", source: { kind: "timer", schedule: "cron", cron_expr: "0 8 * * *", timezone_name: "Asia/Shanghai", max_fires: 5 }, action: { kind: "msg", text: "A long instruction that must not be the title" } },
    { ...rule("failed", "exhausted"), name: "Nightly close", source_runtime: "failed", fire_count: 4, next_fire_at: null },
    { ...rule("starting", "active"), name: "Morning sheet", source_runtime: "starting", fire_count: 0, last_fired_at: null },
    { ...rule("stopped", "cancelled"), name: "Old digest", source_runtime: "unavailable", fire_count: 1 },
  ];
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<ContextTriggersRoute target={{ connectionId: "local", contextId: "owner", runId: null }} onNavigate={vi.fn()} />));
  const rows = [...container.querySelectorAll<HTMLElement>(".trigger-rule")];
  expect(rows.map(row => row.dataset.eventId)).toEqual(["named", "cron", "starting", "failed", "stopped"]);
  expect(rows[0]?.querySelector(".trigger-rule-name")?.textContent).toBe("Morning export");
  const namedFacts = rows[0]?.querySelector(".trigger-rule-facts")?.textContent ?? "";
  expect(namedFacts).toContain(t("personal.eventNeverFired"));
  expect(namedFacts).not.toContain(t("personal.eventFireCount", { count: 0 }));
  expect(namedFacts).not.toContain("Do not use this paragraph");
  const cronFacts = rows[1]?.querySelector(".trigger-rule-facts")?.textContent ?? "";
  expect(rows[1]?.querySelector(".trigger-rule-name")?.textContent).toBe(t("events.sourceKind.timer"));
  expect(cronFacts).toContain(t("events.source.cronScheduled"));
  expect(cronFacts).toContain("Asia/Shanghai");
  expect(cronFacts).not.toContain("0 8 * * *");
  expect(cronFacts).not.toContain("A long instruction");
  const failedFacts = rows[3]?.querySelector(".trigger-rule-facts")?.textContent ?? "";
  expect(rows[3]?.querySelector(".trigger-rule-name")?.textContent).toBe("Nightly close");
  expect(failedFacts).toContain(t("events.subscriptionStatus.exhausted"));
  expect(failedFacts).toContain(t("personal.sourceRuntime.failed"));
  expect(failedFacts).not.toContain(t("events.fireTimeline.outcomeFailed"));
  expect(failedFacts).not.toContain(t("personal.eventNeverFired"));
  const startingFacts = rows[2]?.querySelector(".trigger-rule-facts")?.textContent ?? "";
  expect(startingFacts).toContain(t("personal.sourceRuntime.starting"));
  expect(startingFacts).not.toContain(t("events.fireTimeline.outcomeFailed"));
  const stoppedFacts = rows[4]?.querySelector(".trigger-rule-facts")?.textContent ?? "";
  expect(stoppedFacts).toContain(t("events.subscriptionStatus.cancelled"));
  expect(stoppedFacts).not.toContain(t("personal.sourceRuntime.unavailable"));
  await act(async () => root.unmount());
});

it("shows the empty state when the Agent has no rules", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  rules.items = [rule("watch", "active", "runtime")];
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<ContextTriggersRoute target={{ connectionId: "local", contextId: "owner", runId: null }} onNavigate={vi.fn()} />));
  expect(container.querySelectorAll(".trigger-rule")).toHaveLength(0);
  const empty = container.querySelector(".surface-empty-state");
  expect(empty?.querySelector("strong")?.textContent).toBe(t("events.triggers.emptyTitle"));
  expect(empty?.querySelector("p")?.textContent).toBe(t("events.triggers.emptyBody"));
  await act(async () => root.unmount());
});

it("shows a paused scheduled command with its last run and why it paused", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  rules.items = [
    { ...rule("check", "paused"), name: "Vault check", action: { kind: "spawn" }, last_run: { fired_at: 1_800_000_000, outcome: "succeeded", exit_code: 3 }, pause_reason: "consecutive_failures" },
    { ...rule("digest", "active"), name: "Digest" },
  ];
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<ContextTriggersRoute target={{ connectionId: "local", contextId: "owner", runId: null }} onNavigate={vi.fn()} />));
  const rows = [...container.querySelectorAll<HTMLElement>(".trigger-rule")];
  expect(rows.map(row => row.dataset.eventId)).toEqual(["digest", "check"]);
  const paused = rows[1]?.querySelector(".trigger-rule-facts")?.textContent ?? "";
  expect(paused).toContain(t("events.subscriptionStatus.paused"));
  expect(paused).toContain(t("events.lastRun.exited", { at: formatTimestamp(1_800_000_000), code: 3 }));
  expect(paused).toContain(t("events.pauseReason.consecutive_failures"));
  const active = rows[0]?.querySelector(".trigger-rule-facts")?.textContent ?? "";
  expect(active).not.toContain(t("events.pauseReason.consecutive_failures"));
  await act(async () => root.unmount());
});

it.each(["retry", "message"] as const)("states held firings until a %s instead of a next fire time", async heldUntil => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  progress.firingsHeldUntil = heldUntil;
  rules.items = [{ ...rule("tick", "active"), source: { kind: "timer", schedule: "every", seconds: 40, max_fires: null } }, rule("old", "cancelled")];
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<ContextTriggersRoute target={{ connectionId: "local", contextId: "owner", runId: null }} onNavigate={vi.fn()} />));
    const [held, cancelled] = [...container.querySelectorAll<HTMLElement>(".trigger-rule")];
    const facts = held?.querySelector(".trigger-rule-facts")?.textContent ?? "";
    expect(facts).toContain(t(heldUntil === "retry" ? "personal.agentLine.firingsHeldRetry" : "personal.agentLine.firingsHeldMessage"));
    expect(facts).toContain(formatInterval(40));
    expect(facts).not.toContain(t("events.subscriptionStatus.active"));
    expect(facts).not.toContain(formatTimestamp(1_900_000_000));
    expect(held?.querySelector(".status-dot")?.classList.contains("is-active")).toBe(false);
    expect(cancelled?.querySelector(".trigger-rule-facts")?.textContent).toContain(t("events.subscriptionStatus.cancelled"));
  } finally { await act(async () => root.unmount()); progress.firingsHeldUntil = null; }
});
