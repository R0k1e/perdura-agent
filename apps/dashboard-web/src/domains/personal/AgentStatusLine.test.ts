import { expect, it } from "vitest";
import type { DashboardContextProgressViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { presentedAgentStatus, presentedDirectoryStatus, presentedStatusTone } from "./AgentStatusLine";
import { processingStateOf } from "@/domains/chat/channelProcessingState";

const progress = (fields: object) => ({ pending_requests: [], runs: [], work_items: [], attention_run_id: null, continuation_conditions: [], observed_at: 100, ...fields }) as unknown as DashboardContextProgressViewOutput;
const run = (phase: string, started_at: number | null = 60) => ({ phase, admitted_at: 50, started_at });
const waiting = (wait: object) => [{ wait: { wait } }];

it("states the Agent's state from its recorded Runs, requests and waits", () => {
  expect(presentedAgentStatus(progress({ runs: [run("running")] }))).toMatchObject({ state: "working", startedAt: 60 });
  expect(presentedAgentStatus(progress({ runs: [run("queued")] }))).toMatchObject({ state: "working", startedAt: null });
  expect(presentedAgentStatus(progress({ runs: [run("running")], pending_requests: [{}] }))?.state).toBe("needs_you");
  expect(presentedAgentStatus(progress({ runs: [run("failed")], attention_run_id: "failed" }))?.state).toBe("failed");
  expect(presentedAgentStatus(progress({ runs: [{ ...run("failed"), failure_cause: "environment_failed" }], attention_run_id: "failed" }))?.label).toContain(t("personal.runFailure.cause.environment_failed"));
  expect(presentedAgentStatus(progress({ runs: [run("succeeded")] }))?.state).toBe("idle");
  expect(presentedAgentStatus(progress({ runs: [] }))?.state).toBe("idle");
  expect(presentedAgentStatus(undefined)).toBeNull();
});

it("states a CodeRun wait even while the Agent can process another message", () => {
  const code_execution = { active: true, queued: 0, waits: ["download"] };
  const label = t("personal.agentLine.codeWaitDownload");
  expect(presentedAgentStatus(progress({ code_execution }))).toMatchObject({ state: "waiting", label });
  expect(presentedDirectoryStatus(listed({ code_execution }))).toMatchObject({ state: "waiting", label });
  expect(presentedAgentStatus(progress({ code_execution, runs: [run("queued")] }))).toMatchObject({
    state: "working",
    label: `${t("personal.agentLine.working")} · ${label}`,
  });
});

it("names a wait only when it waits for something specific, and still states a wait that names nothing", () => {
  const reply = { kind: "message", matches: [{ reply_to: "question", cel_condition: null }], deadline_at: null };
  expect(presentedAgentStatus(progress({ runs: [run("waiting")], work_items: waiting(reply), waits_only_for_reply: true }))?.state).toBe("idle");
  const file = { kind: "message", matches: [{ reply_to: null, cel_condition: { expression: 'message.gist.subscription_id == "event:log"' } }], deadline_at: null };
  const conditions = [{ event_id: "event:log", source: { kind: "file", paths: ["app.log"] } }];
  expect(presentedAgentStatus(progress({ runs: [run("waiting")], work_items: waiting(file), continuation_conditions: conditions }))?.label).toContain("app.log");
  expect(presentedAgentStatus(progress({ runs: [run("waiting")], waits_only_for_reply: true }))?.state).toBe("idle");
  const unnamed = presentedAgentStatus(progress({ runs: [run("waiting")], work_items: [] }));
  expect(unnamed?.state).toBe("waiting");
  expect(unnamed?.label).not.toBe(presentedAgentStatus(progress({ runs: [run("waiting")], work_items: waiting(file), continuation_conditions: conditions }))?.label);
});

it("gives the chat footer the state the header states, for a finished job and for a real wait", () => {
  const reply = { kind: "message", matches: [{ reply_to: "question", cel_condition: null }], deadline_at: null };
  const finished = progress({ runs: [run("waiting")], work_items: waiting(reply), waits_only_for_reply: true });
  expect(processingStateOf(presentedAgentStatus(finished))).toBe("idle");
  const file = { kind: "message", matches: [{ reply_to: null, cel_condition: { expression: 'message.gist.subscription_id == "event:log"' } }], deadline_at: null };
  const conditions = [{ event_id: "event:log", source: { kind: "file", paths: ["app.log"] } }];
  const awaiting = progress({ runs: [run("waiting")], work_items: waiting(file), continuation_conditions: conditions });
  expect(processingStateOf(presentedAgentStatus(awaiting))).toBe("waiting");
  expect(processingStateOf(presentedAgentStatus(progress({ runs: [run("running")] })))).toBe("working");
  expect(processingStateOf(presentedAgentStatus(progress({ runs: [run("running")], pending_requests: [{}] })))).toBe("decision");
});

it("states an archived workspace as archived whatever its last Run recorded", () => {
  for (const phase of ["waiting", "running", "succeeded"]) {
    const status = presentedAgentStatus(progress({ runs: [run(phase)] }), "closed");
    expect(status?.state).toBe("archived");
    expect(processingStateOf(status)).toBe("idle");
  }
  expect(presentedAgentStatus(progress({ runs: [run("running")] }), "open")?.state).toBe("working");
});

const listed = (fields: object) => ({ context_id: "work", lifecycle: "open", pending_request_count: 0, failed_run_count: 0, latest_run: null, waits_only_for_reply: false, ...fields }) as unknown as Parameters<typeof presentedDirectoryStatus>[0];

it("states a listed workspace as its conversation header does, from the same facts", () => {
  // An Agent parked only on a reply is idle on every surface, not waiting for a condition.
  expect(presentedDirectoryStatus(listed({ latest_run: run("waiting"), waits_only_for_reply: true })).state).toBe("idle");
  expect(presentedDirectoryStatus(listed({ latest_run: run("waiting") })).state).toBe("waiting");
  expect(presentedDirectoryStatus(listed({ latest_run: run("running") })).state).toBe("working");
  expect(presentedDirectoryStatus(listed({ pending_request_count: 2, latest_run: run("running") })).state).toBe("needs_you");
  expect(presentedDirectoryStatus(listed({ lifecycle: "closed", latest_run: run("waiting") })).state).toBe("archived");
  expect(presentedStatusTone("idle")).toBe("neutral");
  expect(presentedStatusTone("waiting")).toBe("wait");
});

it.each([Locale.EN, Locale.ZH_CN])("states the matched timer’s next fire in %s", locale => {
  const previous = getLocale();
  setLocale(locale);
  try {
    const next = Date.UTC(2026, 10, 24, 13, 30) / 1000;
    const deadline = next + 3600;
    const wait = { kind: "message", matches: [{ cel_condition: { expression: 'message.gist.subscription_id == "event:release"' } }], deadline_at: deadline };
    const timer = { event_id: "event:release", source: { kind: "timer", schedule: { after_seconds: 7200 } }, next_fire_at: next };
    const other = { ...timer, event_id: "event:other", next_fire_at: next - 1800 };
    const status = presentedAgentStatus(progress({ runs: [run("waiting")], work_items: waiting(wait), continuation_conditions: [other, timer] }));
    expect(status?.state).toBe("waiting");
    expect(status?.label).toContain(formatAbsoluteInstant(next));
    expect(status?.label).not.toContain(formatAbsoluteInstant(deadline));
    expect(status?.label).not.toContain(formatAbsoluteInstant(other.next_fire_at));
  } finally {
    setLocale(previous);
  }
});

it("states the newest Run's failure, not an older Run still recorded as parked", () => {
  const parked = { ...run("waiting"), admitted_at: 10 };
  const failed = { ...run("failed"), admitted_at: 20, failure_cause: "model_request_failed" };
  const status = presentedAgentStatus(progress({ runs: [failed, parked], attention_run_id: "failed", waits_only_for_reply: true }));
  expect(status?.state).toBe("failed");
  // Its timer's firings are held until Try again, which the line says instead of a firing time.
  const held = presentedAgentStatus(progress({ runs: [failed, parked], attention_run_id: "failed", firings_held_until: "retry", continuation_conditions: [{ event_id: "tick", source: { kind: "timer", schedule: "every", seconds: 45 }, next_fire_at: 300 }] }));
  expect(held?.state).toBe("failed");
  expect(held?.label).toContain(t("personal.agentLine.firingsHeldRetry"));
  expect(held?.label).not.toContain(formatAbsoluteInstant(300));
  expect(presentedDirectoryStatus(listed({ latest_run: failed, failed_run_count: 1, firings_held_until: "retry" })).label).toBe(held?.label);
});

it("states a missing workspace folder as the failure's cause and a provider being retried instead of working", () => {
  const failed = presentedAgentStatus(progress({ runs: [{ ...run("failed"), failure_cause: "workspace_folder_missing" }], attention_run_id: "failed" }));
  expect(failed?.state).toBe("failed");
  expect(failed?.label).toContain(t("personal.runFailure.cause.workspace_folder_missing"));
  const retrying = presentedAgentStatus(progress({ runs: [run("running")], provider_retry: { attempts: 3, next_attempt_at: 200 } }));
  expect(retrying?.state).toBe("waiting");
  expect(retrying?.label).toBe(t("personal.agentLine.providerRetry", { count: 3 }));
  expect(processingStateOf(retrying)).toBe("waiting");
});

it("states a listed workspace whose Run waits on a provider retry as its header does, not as working", () => {
  const provider_retry = { attempts: 5, next_attempt_at: 200 };
  const header = presentedAgentStatus(progress({ runs: [run("running")], provider_retry }));
  const listedStatus = presentedDirectoryStatus(listed({ latest_run: run("running"), provider_retry }));
  expect(listedStatus.state).toBe("waiting");
  expect(listedStatus).toEqual(header);
  expect(presentedStatusTone(listedStatus.state)).toBe("wait");
  // Without a retry the same listed Run is working, as before.
  expect(presentedDirectoryStatus(listed({ latest_run: run("running") })).state).toBe("working");
});

it.each([Locale.EN, Locale.ZH_CN])("states a paused workspace as paused in %s, not idle or waiting", locale => {
  const previous = getLocale();
  setLocale(locale);
  try {
    for (const phase of ["waiting", "paused", "succeeded"]) {
      const status = presentedAgentStatus(progress({ runs: [run(phase)], paused: true, waits_only_for_reply: true }));
      expect(status).toEqual({ state: "paused", label: t("personal.agentLine.paused") });
      expect(presentedDirectoryStatus(listed({ latest_run: run(phase), paused: true }))).toEqual(status);
    }
    expect(presentedStatusTone("paused")).toBe("wait");
    // A question for the person still comes first.
    expect(presentedAgentStatus(progress({ runs: [run("waiting")], paused: true, pending_requests: [{}] }))?.state).toBe("needs_you");
  } finally { setLocale(previous); }
});
