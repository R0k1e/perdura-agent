import { describe, expect, it } from "vitest";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import type { OperationOutcome, DashboardContextEventOutput } from "@/generated/ui/schemas";
import {
  OutcomeClass,
  actionBody,
  describeAction,
  describeRule,
  describeSource,
  formatInterval,
  formatTimestamp,
  outcomeClassOf,
  sourceRecordFields,
  subscriptionStatusLabel,
  triggerExecutionSummary,
  triggerScheduleFacts,
  triggerScheduleLine,
  triggerTitle,
} from "./eventsFormat";
import type { EventActivity } from "./eventsFormat";

type EventOverrides = Partial<DashboardContextEventOutput> & {
  context_id?: string;
  sourceKind?: "timer" | "webhook" | "file";
  actionKind?: "msg" | "code";
  // "after" is not a wire schedule value: a one-shot relative timer is
  // `every` with `max_fires: 1`.
  schedule?: "at" | "every" | "cron" | null;
  fire_at?: number | null;
  interval_s?: number | null;
  max_fires?: number;
  cron_expr?: string | null;
  fired_at?: number | null;
};

it("uses stop wording while explaining that cancellation is permanent", () => {
  const previous = getLocale();
  try {
    setLocale(Locale.ZH_CN);
    expect(subscriptionStatusLabel("cancelled")).toBe("已停止");
    expect(t("events.cancel.confirmConsequence")).toContain("无法恢复");
    setLocale(Locale.EN);
    expect(subscriptionStatusLabel("cancelled")).toBe("Stopped");
    expect(t("events.cancel.confirmConsequence")).toContain("cannot be restored");
  } finally { setLocale(previous); }
});

function event(overrides: EventOverrides): DashboardContextEventOutput {
  const sourceKind = overrides.sourceKind ?? overrides.source?.kind ?? "timer";
  const actionKind = overrides.actionKind ?? overrides.action?.kind ?? "msg";
  const schedule = overrides.schedule ?? "at";
  const source = overrides.source ?? (sourceKind === "timer"
    ? schedule === "every" ? { kind: "timer", schedule: "every", seconds: overrides.interval_s ?? 60, max_fires: overrides.max_fires ?? 3 } : schedule === "cron" ? { kind: "timer", schedule: "cron", cron_expr: overrides.cron_expr ?? "0 * * * *", max_fires: overrides.max_fires ?? 3 } : { kind: "timer", schedule: "at", fire_at: overrides.fire_at ?? 0 }
    : sourceKind === "webhook"
      ? { kind: "webhook", endpoint_id: "hook", condition: null, ingress_url: "https://perdura.local:8443/ingress/v1/webhooks/hook" }
      : { kind: "file", root: "run_workdir", paths: ["**/*"], changes: ["modified"], recursive: true });
  const action = overrides.action ?? (actionKind === "msg"
    ? { kind: "msg", text: "wake" }
    : { kind: "code", name: "code", program: "return None", arguments_ref: { python_value_id: "0".repeat(64) } });
  const { context_id: _taskId, sourceKind: _sourceKind, actionKind: _actionKind, schedule: _schedule, fire_at: _fireAt, interval_s: _interval, max_fires: _maxFires, cron_expr: _cron, fired_at: _firedAt, ...rest } = overrides;
  return {
    event_id: "e1",
    origin: "agent",
    owner_context_id: _taskId ?? "context-a",
    source,
    action,
    status: "active",
    fire_count: 0,
    source_runtime: "ready",
    registered_at: 0,
    next_fire_at: _fireAt ?? null,
    last_fired_at: _firedAt ?? null,
    ...rest,
  };
}

function detailValue(
  side: { detail: readonly { label: string; value: string }[] },
  label: string,
): string | undefined {
  return side.detail.find((field) => field.label === label)?.value;
}

describe("formatInterval", () => {
  it("states elapsed durations in whole hours, minutes, or seconds, and reads inside a Chinese sentence", () => {
    const previous = getLocale();
    try {
      setLocale(Locale.EN);
      expect(formatInterval(86400)).toMatch(/^24\D+$/u);
      expect(formatInterval(604800)).toMatch(/^168\D+$/u);
      expect(formatInterval(5400)).toMatch(/^90\D+$/u);
      expect(formatInterval(90)).toMatch(/^90\D+$/u);
      expect(formatInterval(5400)).not.toBe(formatInterval(90));
      expect(formatInterval(0)).toMatch(/^0\D+$/u);
      expect(formatInterval(86400)).not.toMatch(/day/i);
      expect(formatInterval(604800)).not.toMatch(/week/i);
      setLocale(Locale.ZH_CN);
      expect(formatInterval(45)).toBe("45 秒");
      expect(formatInterval(900)).toBe("15 分钟");
      expect(formatInterval(86400)).toBe("24 小时");
      expect(formatInterval(604800)).not.toContain("周");
    } finally { setLocale(previous); }
  });
});

describe("trigger presentation", () => {
  it("uses the recorded name and otherwise the source kind", () => {
    expect(triggerTitle({ ...event({}), name: "Morning export" })).toBe("Morning export");
    expect(triggerTitle(event({}))).toBe(t("events.sourceKind.timer"));
  });

  it("states an elapsed interval and a cron zone, and repeats a next fire only when the schedule does not name it", () => {
    const elapsedLine = triggerScheduleLine(event({ schedule: "every", interval_s: 86400, max_fires: 4, fire_at: 1_900_000_000 }));
    expect(elapsedLine).toContain(formatInterval(86400));
    expect(elapsedLine).toContain(t("events.overview.nextFireAt", { at: formatTimestamp(1_900_000_000) }));
    expect(elapsedLine).not.toMatch(/day/i);
    expect(triggerScheduleFacts(event({ schedule: "every", interval_s: 86400, max_fires: 4, fire_at: 1_900_000_000 })).next).not.toBeNull();
    const cron = triggerScheduleLine(event({
      schedule: "cron",
      fire_at: 1_900_000_000,
      source: { kind: "timer", schedule: "cron", cron_expr: "0 8 * * *", timezone_name: "Asia/Shanghai", max_fires: 3 },
    }));
    expect(cron).toContain(t("events.source.cronScheduled"));
    expect(cron).toContain("Asia/Shanghai");
    expect(cron).toContain(t("events.overview.nextFireAt", { at: formatTimestamp(1_900_000_000) }));
    expect(cron).not.toContain("0 8 * * *");
    const once = triggerScheduleLine(event({ schedule: "at", fire_at: 1_800_000_000 }));
    expect(once).toContain(formatTimestamp(1_800_000_000));
    expect(once).not.toContain(t("events.overview.nextFireAt", { at: formatTimestamp(1_800_000_000) }));
    expect(triggerScheduleFacts(event({ schedule: "at", fire_at: 1_800_000_000 })).next).toBeNull();
  });

  it("keeps exact seconds in the source record and reuses the source parameter catalog", () => {
    const interval = sourceRecordFields(event({ schedule: "every", interval_s: 86400, max_fires: 4, event_id: "daily" }));
    expect(interval.find((field) => field.label === t("events.detail.rawInterval"))?.value).toBe("86400");
    expect(interval.map((field) => field.value)).toContain("4");
    expect(interval.map((field) => field.value)).not.toContain(formatInterval(86400));
    const cron = sourceRecordFields(event({
      schedule: "cron",
      source: { kind: "timer", schedule: "cron", cron_expr: "0 8 * * *", timezone_name: "Asia/Shanghai", max_fires: 3 },
    }));
    expect(cron.map((field) => field.value)).toEqual(expect.arrayContaining(["0 8 * * *", "Asia/Shanghai", "3"]));
  });

  it("does not pair a zero count with never fired, and states non-ready sources without inventing an action outcome", () => {
    const never = triggerExecutionSummary(event({ fired_at: null }));
    expect(never).toBe(t("personal.eventNeverFired"));
    expect(never).not.toContain(t("personal.eventFireCount", { count: 0 }));
    const fired = triggerExecutionSummary(event({ fire_count: 3, fired_at: 1_800_000_000, source_runtime: "failed", status: "exhausted" }));
    expect(fired).toContain(t("personal.eventFireCount", { count: 3 }));
    expect(fired).toContain(t("personal.sourceRuntime.failed"));
    expect(fired).not.toContain(t("events.fireTimeline.outcomeFailed"));
    expect(fired).not.toContain(t("personal.eventNeverFired"));
    const starting = triggerExecutionSummary(event({ source_runtime: "starting", status: "active" }));
    expect(starting).toContain(t("personal.sourceRuntime.starting"));
    const unavailable = triggerExecutionSummary(event({ source_runtime: "unavailable", status: "active", fire_count: 1, fired_at: 1_800_000_000 }));
    expect(unavailable).toContain(t("personal.sourceRuntime.unavailable"));
    const stopped = triggerExecutionSummary(event({ source_runtime: "unavailable", status: "cancelled", fire_count: 1, fired_at: 1_800_000_000 }));
    expect(stopped).not.toContain(t("personal.sourceRuntime.unavailable"));
    expect(triggerExecutionSummary(event({ source_runtime: "starting", status: "active" }), { source: false })).not.toContain(t("personal.sourceRuntime.starting"));
  });

  it("keeps one original action body and the code action's arguments", () => {
    const full = `Review the report\n${"x".repeat(200)}`;
    const presented = actionBody({ kind: "msg", text: full });
    expect(presented.collapses).toBe(true);
    expect(presented.code).toBe(false);
    expect(presented.text).toBe(full);
    expect(presented.facts).toEqual([]);
    expect(actionBody({ kind: "msg", text: "Review the report" }).collapses).toBe(false);
    const program = `import os\n${"print(path)\n".repeat(8)}`;
    const code = actionBody({
      kind: "code",
      name: "analyse",
      program,
      arguments_ref: { python_value_id: "0".repeat(64) },
      arguments_excerpt: "{\"limit\": 3}",
    });
    expect(code.code).toBe(true);
    expect(code.text).toBe(program);
    expect(code.facts.map((field) => field.value)).toEqual(["analyse", "{\"limit\": 3}"]);
  });
});

// `formatTimestamp` is a re-export of `primitives/timeFormat`'s
// `formatAbsoluteInstant` — see `primitives/timeFormat.test.ts` for the
// property-style coverage of the guard, the year rule, and the preferred
// zone. These two cases pin the specific bugs this file used to carry on its
// own: a guard that checked only `null`, and no year at all.
describe("formatTimestamp", () => {
  it("guards zero and negative instants the same as null, not just null", () => {
    expect(formatTimestamp(0)).toBe(formatTimestamp(null));
    expect(formatTimestamp(-1)).toBe(formatTimestamp(null));
  });

  it("shows a year once the instant falls outside the current year", () => {
    const lastYear = Math.floor(Date.UTC(new Date().getUTCFullYear() - 1, 0, 5) / 1000);
    expect(formatTimestamp(lastYear)).toMatch(/\d{4}/);
  });
});

describe("describeSource", () => {
  it("states what varies per event rather than what its kind does in general", () => {
    const descriptions = [
      event({ schedule: "every", interval_s: 900, max_fires: 3 }),
      event({ schedule: "cron", cron_expr: "0 9 * * 1-5", max_fires: 5 }),
      event({ schedule: "every", interval_s: 1500, max_fires: 1 }),
      event({ sourceKind: "webhook", schedule: null }),
    ].map(describeSource);
    const headlines = descriptions.map(item => item.headline);

    expect(new Set(headlines).size).toBe(4);
    expect(headlines[0]).toContain(formatInterval(900));
    expect(headlines[1]).not.toContain("0 9 * * 1-5");
    expect(headlines[1]).toContain("Scheduled");
    expect(headlines[2]).toContain(formatInterval(1500));
    expect(descriptions[0]?.detail.map(field => field.value)).toContain("3");
    expect(descriptions[1]?.detail.map(field => field.value)).toContain("5");
  });

  // The instant is the whole content of a one-shot timer. The surface used to
  // hold it and print a fixed sentence instead. Rendered through the shared
  // `formatTimestamp` authority rather than a second ad hoc `toLocaleString`
  // call, so this assertion cannot drift from what the surface itself shows
  // (including the year, once `fire_at` falls outside the current year).
  it("states the instant a one-shot timer fires at", () => {
    const source = describeSource(event({ schedule: "at", fire_at: 1_800_000_000 }));

    expect(source.headline).toContain(formatTimestamp(1_800_000_000));
    expect(source.headline).not.toContain("undefined");
    expect(source.headline).not.toContain("NaN");
  });



  // The URL is the one thing a reader needs to make the call, and only the
  // backend can derive it.
  it("leads a webhook with the URL its calls arrive on and keeps its condition", () => {
    const source = describeSource(
      event({
        source: {
          kind: "webhook",
          endpoint_id: "wh-7a2",
          condition: { expression: "webhook.payload.state == 'open'" },
          ingress_url: "https://perdura.local:8443/ingress/v1/webhooks/wh-7a2",
        },
      }),
    );

    expect(source.headline).toBe(
      "https://perdura.local:8443/ingress/v1/webhooks/wh-7a2",
    );
    expect(source.detail.map((field) => field.value)).toEqual([
      "webhook.payload.state == 'open'",
    ]);
  });

  // A condition nobody set is not an empty condition; the detail says nothing
  // about it rather than showing a blank row. With the URL already on the row,
  // such a webhook has nothing left for an expansion to hold.
  it("has nothing to expand on a webhook whose URL is its whole content", () => {
    const source = describeSource(event({ sourceKind: "webhook" }));

    expect(source.detail).toEqual([]);
  });

  it("leads a file source with its paths and change kinds", () => {
    const source = describeSource(
      event({
        source: {
          kind: "file", root: "run_workdir",
          paths: ["src/", "docs/"],
          changes: ["modified"],
          recursive: true,
        },
      }),
    );

    expect(source.headline).toContain("src/");
    expect(source.headline).toContain("docs/");
    expect(source.headline).toContain("modified");
  });

  // Forty paths do not fit on a row. The row states a few and how many were
  // left, and the detail holds every one of them.
  it("summarises many watched paths on the row and keeps all of them in detail", () => {
    const paths = Array.from({ length: 40 }, (_, index) => `dir-${index}/`);
    const source = describeSource(
      event({
        source: { kind: "file", root: "run_workdir", paths, changes: ["created"], recursive: true },
      }),
    );

    expect(source.headline).toContain("dir-0/");
    expect(source.headline).not.toContain("dir-39/");
    expect(source.headline).toContain("37");
    const listed = source.detail.map((field) => field.value).join("\n");
    expect(listed).toContain("dir-0/");
    expect(listed).toContain("dir-39/");
  });

  it("names the kind of every source it describes", () => {
    const kinds = (["timer", "webhook", "file"] as const).map(
      (sourceKind) => describeSource(event({ sourceKind })).kind,
    );

    expect(new Set(kinds).size).toBe(3);
    expect(kinds.every((kind) => kind.length > 0)).toBe(true);
  });
});

describe("describeAction", () => {
  // "Deliver a mailbox message to Ops" is true of every message rule ever
  // written. What the message says is what distinguishes this one.
  it("leads a message action with the text it delivers", () => {
    const action = describeAction(
      event({ action: { kind: "msg", text: "deploy finished, verify staging" } }),
    );

    expect(action.headline).toContain("deploy finished, verify staging");
    expect(detailValue(action, action.detail[0]?.label ?? "")).toContain(
      "deploy finished, verify staging",
    );
  });

  // A body far longer than a row shows a readable prefix, and the expansion
  // holds every character of it.
  it("truncates a long message text visibly and keeps it whole in detail", () => {
    const body = "x".repeat(4096);
    const action = describeAction(event({ action: { kind: "msg", text: body } }));

    expect(action.headline.length).toBeLessThan(200);
    expect(action.headline).toContain("…");
    expect(action.detail.some((field) => field.value === body)).toBe(true);
  });



  // A program's first line is what a reader recognises it by; the rest belongs
  // in the expansion, unaltered.
  it("leads a code action with its program's opening line and keeps the whole program", () => {
    const program = "import os\nfor path in os.listdir('.'):\n    print(path)";
    const action = describeAction(
      event({
        action: {
          kind: "code",
          name: "analyse",
          program,
          arguments_ref: { python_value_id: "0".repeat(64) },
        },
      }),
    );

    expect(action.headline).toContain("import os");
    expect(action.headline).not.toContain("print(path)");
    expect(action.detail.some((field) => field.value === program)).toBe(true);
  });

  it("names the kind of every action it describes", () => {
    const kinds = (["msg", "code"] as const).map(
      (actionKind) => describeAction(event({ actionKind })).kind,
    );

    expect(new Set(kinds).size).toBe(2);
    expect(kinds.every((kind) => kind.length > 0)).toBe(true);
  });
});

describe("describeRule", () => {
  it("joins readable source and action summaries for a timeline bar", () => {
    const rule = describeRule(
      event({
        schedule: "cron",
        cron_expr: "0 20 * * *",
        fire_at: 1_786_363_200,
        action: {
          kind: "msg",
          text: "每日发送 hi",
        },
      }),
    );

    expect(rule).toContain("Scheduled");
    expect(rule).toContain("每日发送 hi");
    expect(rule).not.toBe("0 20 * * *");
  });
});

// The row already states the headline. An expansion that repeats it verbatim
// makes a reader read one fact twice to find out the second copy adds nothing.
describe("detail is not a second statement of the headline", () => {
  it("drops a source field the row already stated in full", () => {
    const source = describeSource(
      event({
        source: {
          kind: "webhook",
          endpoint_id: "wh-1",
          condition: null,
          ingress_url: "https://perdura.local/ingress/v1/webhooks/wh-1",
        },
      }),
    );

    expect(source.headline).toBe("https://perdura.local/ingress/v1/webhooks/wh-1");
    expect(source.detail.map((field) => field.value)).not.toContain(source.headline);
  });


  it("keeps a field the row could only abridge", () => {
    const program = "import os\nfor path in os.listdir('.'):\n    print(path)";
    const action = describeAction(
      event({
        action: {
          kind: "code",
          name: "analyse",
          program,
          arguments_ref: { python_value_id: "0".repeat(64) },
        },
      }),
    );

    expect(action.headline).not.toBe(program);
    expect(action.detail.map((field) => field.value)).toContain(program);
  });

  it("keeps a field the row only embedded in a sentence", () => {
    const source = describeSource(event({ schedule: "cron", cron_expr: "0 9 * * 1-5" }));

    expect(source.headline).not.toBe("0 9 * * 1-5");
    expect(source.detail.map((field) => field.value)).toContain("0 9 * * 1-5");
  });

  it("never restates its own headline, whatever the rule is", () => {
    const rules = [
      event({ schedule: "every", interval_s: 900 }),
      event({ schedule: "cron", cron_expr: "0 9 * * 1-5" }),
      event({ schedule: "every", interval_s: 1500, max_fires: 1 }),
      event({ schedule: "at", fire_at: 1_800_000_000 }),
      event({ sourceKind: "webhook", schedule: null }),
      event({ sourceKind: "file", schedule: null }),
      event({ actionKind: "msg" }),
      event({ actionKind: "msg" }),
      event({ actionKind: "code" }),
    ];

    for (const rule of rules) {
      for (const side of [describeSource(rule), describeAction(rule)]) {
        expect(side.detail.map((field) => field.value)).not.toContain(side.headline);
      }
    }
  });
});

describe("outcomeClassOf", () => {
  function fired(outcome: OperationOutcome | null): EventActivity {
    return {
      activity_id: "act-1",
      event_id: "e1",
      kind: "fired",
      occurred_at: 1_786_000_000,
      occurrence: {
        kind: "timer",
        schedule_id: "sched-1",
        fire_ordinal: 1,
        fired_at: 1_786_000_000,
      },
      execution: { kind: "msg", owner_context_id: "context-1" },
      outcome,
    };
  }

  it("reads only a recorded success as a success", () => {
    expect(outcomeClassOf(fired("succeeded"))).toBe(OutcomeClass.SUCCEEDED);
  });

  // An ending that recorded no terminal result is not a success; the effect may
  // even have applied. Reading it as anything but a failure hides it from the
  // one filter a reader triages with.
  it("reads every faulty ending as a failure", () => {
    for (const outcome of ["failed", "timed_out", "outcome_unknown"] as const) {
      expect(outcomeClassOf(fired(outcome))).toBe(OutcomeClass.FAILED);
    }
  });

  it("reads an action that has not ended, and one stopped by request, as unsettled", () => {
    expect(outcomeClassOf(fired(null))).toBe(OutcomeClass.UNSETTLED);
    expect(outcomeClassOf(fired("cancelled"))).toBe(OutcomeClass.UNSETTLED);
  });

  it("reads a declined occurrence as rejected rather than as an ending", () => {
    const rejection: EventActivity = {
      activity_id: "rej-1",
      event_id: "e1",
      kind: "source_rejected",
      occurred_at: 1_786_000_000,
      occurrence: {
        kind: "webhook",
        endpoint_id: "wh-1",
        event_name: "pull_request",
        headers: [],
        payload: {},
        occurred_at: 1_786_000_000,
      },
      rejection: "condition declined",
    };

    expect(outcomeClassOf(rejection)).toBe(OutcomeClass.REJECTED);
  });
});
