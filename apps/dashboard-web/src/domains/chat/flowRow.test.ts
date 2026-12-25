import { describe, expect, it } from "vitest";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import {
  FLOW_DENSITY_CONVERSATION_ONLY,
  FLOW_DENSITY_FULL_ACTIVITY,
  codeRunActivityToFlowRow,
  filterFlowRowsByDensity,
  flowRowDestination,
  flowRowId,
  flowRowSentAt,
  foldCadenceFlowEventFirings,
  foldSilentFlowCodeRuns,
  messageFlowRowKind,
  toChannelFlowMessageShapedRow,
  type ChannelFlowCodeRunDetailRow,
  type ChannelFlowEventFiringDetailRow,
  type ChannelFlowRow,
  type FlowRowKind,
} from "./flowRow";

const ALL_FLOW_ROW_KINDS: readonly FlowRowKind[] = [
  "message",
  "interaction",
  "interaction_reply",
  "spawn",
  "event_firing",
  "code_run",
];

function assertKnownFlowRowKind(kind: FlowRowKind): void {
  switch (kind) {
    case "message":
    case "interaction":
    case "interaction_reply":
    case "spawn":
    case "event_firing":
    case "code_run":
      return;
    default: {
      const exhaustive: never = kind;
      throw new Error(`flow_row_kind_union_is_unchanged: unexpected member ${String(exhaustive)}`);
    }
  }
}

function eventBase(overrides: Partial<ChannelChatEventViewModel>): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", inference_id: "run-1" },
    attachments: [],
    body: "",
    id: "msg-1",
    kind: "agent",
    messageKind: "message",
    replyParent: null,
    replyToMessageId: null,
    interactionRequest: null,
    interactionResponse: null,
    interactionLifecycle: null,
    senderAvatarLabel: "P",
    senderKey: "task:planner",
    senderKind: "task",
    senderName: "Planner",
    senderSourceLabel: null,
    sentAt: 1,
    sentAtLabel: "Jun 23, 10:00",
    originatingCodeRun: null,
    runInboxDeliveries: [],
    workItemIds: [],
    tagLabel: null,
    channel: "channel:group:planning",
    messageId: "msg-1",
    ...overrides,
  };
}

function eventFiringRow(
  overrides: Partial<ChannelFlowEventFiringDetailRow>,
): ChannelFlowEventFiringDetailRow {
  return {
    kind: "event_firing",
    folded: false,
    id: "ef-1",
    activityId: "act-1",
    sentAt: 6,
    sentAtLabel: "10:03",
    subscriptionId: "sub-1",
    subscriptionLabel: "Nightly rebuild",
    outcome: "succeeded",
    cadence: false,
    ...overrides,
  };
}

function codeRunRow(
  overrides: Partial<ChannelFlowCodeRunDetailRow> = {},
): ChannelFlowCodeRunDetailRow {
  return {
    kind: "code_run",
    folded: false,
    id: "code_run:run-1",
    number: 1,
    sentAt: 5,
    sentAtLabel: "10:02",
    title: "Read repository files",
    headCallLabel: "files.read()",
    executionMs: 120,
    status: "succeeded",
    origin: "inference",
    wakeKind: "code",
    changes: [],
    namespaceChangesRecorded: true,
    codeRun: { context_id: "job-1", inference_id: "inf-1", code_run_id: "run-1" },
    ...overrides,
  };
}

describe("FlowRowKind", () => {
  it("has exactly its six members, unchanged in name or count (flow_row_kind_union_is_unchanged)", () => {
    ALL_FLOW_ROW_KINDS.forEach(assertKnownFlowRowKind);
    expect(ALL_FLOW_ROW_KINDS).toHaveLength(6);
    expect(new Set(ALL_FLOW_ROW_KINDS).size).toBe(6);
    expect([...ALL_FLOW_ROW_KINDS].sort()).toEqual(
      ["code_run", "event_firing", "interaction", "interaction_reply", "message", "spawn"].sort(),
    );
  });
});

describe("messageFlowRowKind", () => {
  it("reads message for an event with neither an interaction request nor response", () => {
    expect(messageFlowRowKind(eventBase({}))).toBe("message");
  });

  it("reads interaction for an event carrying a request", () => {
    expect(
      messageFlowRowKind(
        eventBase({
          interactionRequest: {
            intent: "confirmation",
            title: "Confirm",
            body: "Proceed?",
            allow_comment: true,
            cancel_label: "Cancel",
            comment_placeholder: "",
          },
        }),
      ),
    ).toBe("interaction");
  });

  it("reads interaction_reply for an event carrying a response", () => {
    expect(
      messageFlowRowKind(
        eventBase({
          interactionResponse: {
            intent: "confirmation",
            confirmed: true,
            comment: "",
          },
        }),
      ),
    ).toBe("interaction_reply");
  });
});

describe("toChannelFlowMessageShapedRow", () => {
  it("wraps a plain event as a message row", () => {
    const event = eventBase({});
    expect(toChannelFlowMessageShapedRow(event)).toEqual({ kind: "message", event });
  });

  it("wraps a request event as an interaction row", () => {
    const event = eventBase({
      interactionRequest: {
        intent: "confirmation",
        title: "Confirm",
        body: "Proceed?",
        allow_comment: true,
        cancel_label: "Cancel",
        comment_placeholder: "",
      },
    });
    expect(toChannelFlowMessageShapedRow(event)).toEqual({ kind: "interaction", event });
  });
});

describe("flowRowSentAt / flowRowId", () => {
  it("reads sentAt and id off the wrapped event for a message-shaped row", () => {
    const event = eventBase({ id: "m-1", sentAt: 42 });
    const row: ChannelFlowRow = { kind: "message", event };
    expect(flowRowSentAt(row)).toBe(42);
    expect(flowRowId(row)).toBe("m-1");
  });

  it("reads sentAt and id off the row itself for a spawn row", () => {
    const row: ChannelFlowRow = {
      kind: "spawn",
      id: "spawn-1",
      sentAt: 7,
      sentAtLabel: "10:01",
      spawnedContextId: "task-2",
      spawnedContextLabel: "Verify contract",
      originatingCodeRun: null,
    };
    expect(flowRowSentAt(row)).toBe(7);
    expect(flowRowId(row)).toBe("spawn-1");
  });

  it("reads sentAt and id off the row itself for a code_run row", () => {
    const row = codeRunRow({ id: "code_run:cr-9", sentAt: 99 });
    expect(flowRowSentAt(row)).toBe(99);
    expect(flowRowId(row)).toBe("code_run:cr-9");
  });

});

describe("filterFlowRowsByDensity", () => {
  it("keeps only the exchange in conversation-only — no code_run, no firing", () => {
    const rows: ChannelFlowRow[] = [
      { kind: "message", event: eventBase({ id: "m-1" }) },
      codeRunRow({ id: "code_run:1" }),
      {
        kind: "spawn",
        id: "sp-1",
        sentAt: 5,
        sentAtLabel: "10:02",
        spawnedContextId: "task-3",
        spawnedContextLabel: "Draft release notes",
        originatingCodeRun: null,
      },
      eventFiringRow({}),
    ];
    const visible = filterFlowRowsByDensity(rows, FLOW_DENSITY_CONVERSATION_ONLY);
    expect(visible.map((row) => row.kind)).toEqual(["message", "spawn"]);
  });

  // A subscription reaching its hour is the clock, not a correspondent, so no
  // firing belongs in the exchange — not a heartbeat's, and not a one-off
  // webhook's either. Both are stated in full activity instead.
  it("excludes a one-off firing from conversation-only too, not just a recurring one", () => {
    const rows: ChannelFlowRow[] = [
      eventFiringRow({ id: "ef-1", sentAt: 1, subscriptionId: "cron-1", cadence: false }),
      eventFiringRow({ id: "ef-2", sentAt: 2, subscriptionId: "hook-1", cadence: false }),
    ];
    expect(filterFlowRowsByDensity(rows, FLOW_DENSITY_CONVERSATION_ONLY)).toEqual([]);
  });

  it("folds a recurring subscription's fires in full activity, stating the real count", () => {
    const rows: ChannelFlowRow[] = [
      eventFiringRow({ id: "ef-1", sentAt: 1, sentAtLabel: "10:00", cadence: true }),
      eventFiringRow({ id: "ef-2", sentAt: 2, sentAtLabel: "10:05", cadence: true }),
      eventFiringRow({ id: "ef-3", sentAt: 3, sentAtLabel: "10:10", cadence: true }),
    ];
    const visible = filterFlowRowsByDensity(rows, FLOW_DENSITY_FULL_ACTIVITY);
    expect(visible).toHaveLength(1);
    const [row] = visible;
    if (row.kind !== "event_firing" || !row.folded) {
      throw new Error("expected the three cadence fires to fold into one folded event-firing row");
    }
    expect(row.foldedFiringCount).toBe(3);
    expect(row.spanStartAt).toBe(1);
    expect(row.sentAt).toBe(3);
  });

  it("leaves every fire of a non-cadence subscription individually visible in full activity", () => {
    const rows: ChannelFlowRow[] = [
      eventFiringRow({ id: "ef-1", sentAt: 1, subscriptionId: "cron-1", cadence: false }),
      eventFiringRow({ id: "ef-2", sentAt: 2, subscriptionId: "cron-1", cadence: false }),
    ];
    const visible = filterFlowRowsByDensity(rows, FLOW_DENSITY_FULL_ACTIVITY);
    expect(visible).toHaveLength(2);
    expect(visible.every((row) => row.kind === "event_firing" && !row.folded)).toBe(true);
  });

  it("keeps code_run rows in full activity, hiding maintenance and folding runs of silent ones", () => {
    const rows: ChannelFlowRow[] = [
      codeRunRow({ id: "cr-maint", wakeKind: "maintenance", origin: "inference", changes: [] }),
      codeRunRow({ id: "cr-1", sentAt: 1, changes: [] }),
      codeRunRow({ id: "cr-2", sentAt: 2, changes: [] }),
      codeRunRow({ id: "cr-3", sentAt: 3, changes: [{ changeClass: "variables", count: 1 }] }),
    ];
    const visible = filterFlowRowsByDensity(rows, FLOW_DENSITY_FULL_ACTIVITY);
    expect(visible).toHaveLength(2);
    expect(visible[0]).toMatchObject({ kind: "code_run", folded: true, foldedCodeRunCount: 2 });
    expect(visible[1]).toMatchObject({ kind: "code_run", folded: false, id: "cr-3" });
  });

});

describe("foldSilentFlowCodeRuns", () => {
  it("leaves a lone silent CodeRun rendering individually — folding needs a run of two or more", () => {
    const rows: ChannelFlowRow[] = [codeRunRow({ id: "cr-1", changes: [] })];
    expect(foldSilentFlowCodeRuns(rows)).toEqual(rows);
  });

  it("folds three consecutive silent CodeRuns into one row stating their count", () => {
    const rows: ChannelFlowRow[] = [
      codeRunRow({ id: "cr-1", sentAt: 1, sentAtLabel: "10:00", changes: [] }),
      codeRunRow({ id: "cr-2", sentAt: 2, sentAtLabel: "10:01", changes: [] }),
      codeRunRow({ id: "cr-3", sentAt: 3, sentAtLabel: "10:02", changes: [] }),
    ];
    const folded = foldSilentFlowCodeRuns(rows);
    expect(folded).toHaveLength(1);
    expect(folded[0]).toMatchObject({
      kind: "code_run",
      folded: true,
      foldedCodeRunCount: 3,
      sentAt: 1,
      sentAtLabel: "10:00",
    });
  });

  it("does not fold a CodeRun that recorded a change, even between two silent ones", () => {
    const rows: ChannelFlowRow[] = [
      codeRunRow({ id: "cr-1", sentAt: 1, changes: [] }),
      codeRunRow({ id: "cr-2", sentAt: 2, changes: [{ changeClass: "variables", count: 1 }] }),
      codeRunRow({ id: "cr-3", sentAt: 3, changes: [] }),
    ];
    const folded = foldSilentFlowCodeRuns(rows);
    expect(folded).toHaveLength(3);
    expect(folded.every((row) => row.kind === "code_run" && !row.folded)).toBe(true);
  });

  it("does not fold across a non-code_run row breaking the run", () => {
    const rows: ChannelFlowRow[] = [
      codeRunRow({ id: "cr-1", sentAt: 1, changes: [] }),
      { kind: "message", event: eventBase({ id: "m-1", sentAt: 2 }) },
      codeRunRow({ id: "cr-2", sentAt: 3, changes: [] }),
    ];
    const folded = foldSilentFlowCodeRuns(rows);
    expect(folded).toHaveLength(3);
    expect(folded.map((row) => row.kind)).toEqual(["code_run", "message", "code_run"]);
  });

  it("does not fold a CodeRun with unrecorded namespace counts, even though its changes array is empty", () => {
    const rows: ChannelFlowRow[] = [
      codeRunRow({ id: "cr-1", changes: [], namespaceChangesRecorded: false }),
      codeRunRow({ id: "cr-2", changes: [], namespaceChangesRecorded: false }),
    ];
    const folded = foldSilentFlowCodeRuns(rows);
    expect(folded).toHaveLength(2);
    expect(folded.every((row) => row.kind === "code_run" && !row.folded)).toBe(true);
  });

  it("does not extend a silent run across a CodeRun with unrecorded namespace counts", () => {
    const rows: ChannelFlowRow[] = [
      codeRunRow({ id: "cr-1", sentAt: 1, changes: [], namespaceChangesRecorded: true }),
      codeRunRow({ id: "cr-2", sentAt: 2, changes: [], namespaceChangesRecorded: false }),
      codeRunRow({ id: "cr-3", sentAt: 3, changes: [], namespaceChangesRecorded: true }),
    ];
    const folded = foldSilentFlowCodeRuns(rows);
    expect(folded).toHaveLength(3);
    expect(folded.every((row) => row.kind === "code_run" && !row.folded)).toBe(true);
  });

  it("distinguishes a recorded all-zero CodeRun (foldable) from an unrecorded CodeRun (not foldable)", () => {
    const baseCodeRun = {
      context_id: "job-1",
      inference_id: "inf-1",
      origin: "inference" as const,
      wake_kind: "code" as const,
      status: "succeeded" as const,
      title: null,
      submitted_at: 10,
      started_at: 10,
      settled_at: 10,
      operations: [],
      work_item_transitions: [],
    };
    const recordedZeroA = codeRunActivityToFlowRow({
      kind: "code_run",
      order_key: 1,
      recorded_at: 10,
      code_run: {
        ...baseCodeRun,
        code_run_id: "cr-zero-a",
        number: 1,
        namespace_change_counts: { variables: 0, functions: 0, handles: 0 },
      },
    });
    const recordedZeroB = codeRunActivityToFlowRow({
      kind: "code_run",
      order_key: 2,
      recorded_at: 11,
      code_run: {
        ...baseCodeRun,
        code_run_id: "cr-zero-b",
        number: 2,
        submitted_at: 11,
        namespace_change_counts: { variables: 0, functions: 0, handles: 0 },
      },
    });
    const unrecorded = codeRunActivityToFlowRow({
      kind: "code_run",
      order_key: 3,
      recorded_at: 12,
      code_run: {
        ...baseCodeRun,
        code_run_id: "cr-unrecorded",
        number: 3,
        submitted_at: 12,
        namespace_change_counts: null,
      },
    });
    expect(recordedZeroA?.namespaceChangesRecorded).toBe(true);
    expect(unrecorded?.namespaceChangesRecorded).toBe(false);
    const folded = foldSilentFlowCodeRuns([recordedZeroA!, recordedZeroB!, unrecorded!]);
    expect(folded).toHaveLength(2);
    expect(folded[0]).toMatchObject({ kind: "code_run", folded: true, foldedCodeRunCount: 2 });
    expect(folded[1]).toMatchObject({
      kind: "code_run",
      folded: false,
      codeRun: { context_id: "job-1", inference_id: "inf-1", code_run_id: "cr-unrecorded" },
    });
  });

  it("splits internal calls from external-effect operations and keeps the first error line", () => {
    const row = codeRunActivityToFlowRow({
      kind: "code_run",
      order_key: 4,
      recorded_at: 20,
      code_run: {
        context_id: "job-1",
        inference_id: "inf-1",
        code_run_id: "cr-ops",
        number: 4,
        origin: "inference",
        wake_kind: "code",
        status: "failed",
        title: "Update work and send reply",
        submitted_at: 20,
        started_at: 20,
        settled_at: 20.5,
        execution_ms: 500,
        error: "\n  KeyError: 'missing_secret'  \nTraceback line 2",
        operations: [
          {
            operation_id: "op-1",
            name: "work.create",
            args_excerpt: "goal='Check ledger'",
            certainty: "terminal_result",
            committed_message_ids: [],
            outcome: "succeeded",
            external_effect: false,
          },
          {
            operation_id: "op-2",
            name: "communication.post_message",
            args_excerpt: "text='Done'",
            certainty: "terminal_result",
            committed_message_ids: ["m-1"],
            outcome: "succeeded",
            external_effect: true,
          },
        ],
        work_item_transitions: [],
        namespace_change_counts: { variables: 0, functions: 0, handles: 0 },
      },
    });
    expect(row?.changes).toEqual([
      { changeClass: "calls", count: 1 },
      { changeClass: "operations", count: 1 },
    ]);
    expect(row?.errorSummary).toBe("KeyError: 'missing_secret'");
  });
});

describe("foldCadenceFlowEventFirings", () => {
  it("leaves a lone cadence fire rendering individually — folding needs a group of two or more", () => {
    const rows: ChannelFlowRow[] = [eventFiringRow({ cadence: true })];
    const folded = foldCadenceFlowEventFirings(rows);
    expect(folded).toHaveLength(1);
    expect(folded[0]).toEqual(rows[0]);
  });

  it("folds every fire of the same cadence subscription into one row stating their count and span", () => {
    const rows: ChannelFlowRow[] = [
      eventFiringRow({ id: "ef-1", sentAt: 1, sentAtLabel: "10:00", cadence: true }),
      eventFiringRow({ id: "ef-2", sentAt: 2, sentAtLabel: "10:05", cadence: true }),
      eventFiringRow({ id: "ef-3", sentAt: 3, sentAtLabel: "10:10", cadence: true }),
    ];
    const folded = foldCadenceFlowEventFirings(rows);
    expect(folded).toHaveLength(1);
    const [row] = folded;
    if (row.kind !== "event_firing" || !row.folded) {
      throw new Error("expected a folded event-firing row");
    }
    expect(row.foldedFiringCount).toBe(3);
    expect(row.spanStartAt).toBe(1);
    expect(row.spanStartAtLabel).toBe("10:00");
    expect(row.sentAt).toBe(3);
    expect(row.sentAtLabel).toBe("10:10");
  });

  it("does not fold a non-cadence subscription's repeated fires, even sharing one subscriptionId", () => {
    const rows: ChannelFlowRow[] = [
      eventFiringRow({ id: "ef-1", sentAt: 1, subscriptionId: "cron-1", cadence: false }),
      eventFiringRow({ id: "ef-2", sentAt: 2, subscriptionId: "cron-1", cadence: false }),
    ];
    const folded = foldCadenceFlowEventFirings(rows);
    expect(folded).toHaveLength(2);
    expect(folded.map((row) => (row.kind === "event_firing" ? row.folded : undefined))).toEqual([
      false,
      false,
    ]);
  });

  it("keeps two different cadence subscriptions' fires in two separate folded groups", () => {
    const rows: ChannelFlowRow[] = [
      eventFiringRow({ id: "ef-1", sentAt: 1, subscriptionId: "sub-a", cadence: true }),
      eventFiringRow({ id: "ef-2", sentAt: 2, subscriptionId: "sub-a", cadence: true }),
      eventFiringRow({ id: "ef-3", sentAt: 3, subscriptionId: "sub-b", cadence: true }),
      eventFiringRow({ id: "ef-4", sentAt: 4, subscriptionId: "sub-b", cadence: true }),
    ];
    const folded = foldCadenceFlowEventFirings(rows);
    expect(folded).toHaveLength(2);
    expect(
      folded.every((row) => row.kind === "event_firing" && row.folded && row.foldedFiringCount === 2),
    ).toBe(true);
  });

  // A heartbeat's own fires fold together even when an unrelated row lands
  // between two of them.
  it("folds a cadence subscription's fires across a non-cadence row breaking their adjacency", () => {
    const rows: ChannelFlowRow[] = [
      eventFiringRow({ id: "ef-1", sentAt: 1, cadence: true }),
      { kind: "message", event: eventBase({ id: "m-1", sentAt: 2 }) },
      eventFiringRow({ id: "ef-2", sentAt: 3, cadence: true }),
    ];
    const folded = foldCadenceFlowEventFirings(rows);
    expect(folded.map((row) => row.kind)).toEqual(["message", "event_firing"]);
    const eventFiringResult = folded.find((row) => row.kind === "event_firing");
    if (eventFiringResult === undefined || eventFiringResult.kind !== "event_firing" || !eventFiringResult.folded) {
      throw new Error("expected the two cadence fires to fold into one row despite the message between them");
    }
    expect(eventFiringResult.foldedFiringCount).toBe(2);
  });
});

// Every kind either names a destination — one item's own detail, or the Task the row names — or states
// that it has none, and this is the only place that decision is made.
describe("flowRowDestination", () => {
  it("names the fire itself for an unfolded event_firing row, by activity id", () => {
    expect(
      flowRowDestination(eventFiringRow({ activityId: "act-77", subscriptionId: "sub-1" })),
    ).toEqual({ kind: "focus", focus: { kind: "event", eventId: "sub-1", activityId: "act-77" } });
  });

  it("names the fire and not the subscription that owns it", () => {
    const target = flowRowDestination(
      eventFiringRow({ activityId: "act-77", subscriptionId: "sub-1" }),
    );
    expect(target).toEqual({ kind: "focus", focus: { kind: "event", eventId: "sub-1", activityId: "act-77" } });
  });

  // A spawn row names a Task and nothing else, so the Task is where activating
  // it goes. It is a scope, not an item: no focus kind is invented to carry it,
  // and it is not translated into one of the Task's files, which would
  // open something the reader did not ask for.
  it("names the spawned Task itself for a spawn row", () => {
    expect(
      flowRowDestination({
        kind: "spawn",
        id: "spawn:task-2",
        sentAt: 5,
        sentAtLabel: "10:05",
        spawnedContextId: "task-2",
        spawnedContextLabel: "Verify contract",
        originatingCodeRun: null,
      }),
    ).toEqual({ kind: "context", contextId: "task-2" });
  });

  it("states no detail for a folded group of firings — it names no single fire", () => {
    expect(
      flowRowDestination({
        kind: "event_firing",
        folded: true,
        id: "folded_event_firing:sub-1:ef-9",
        sentAt: 10,
        sentAtLabel: "10:00",
        subscriptionId: "sub-1",
        subscriptionLabel: "Heartbeat",
        foldedFiringCount: 4,
        spanStartAt: 1,
        spanStartAtLabel: "09:00",
      }),
    ).toBeNull();
  });

  it("names the CodeRun by its focus key, not by the flow row id", () => {
    const ref = { context_id: "job-1", inference_id: "inf-7", code_run_id: "cr-real" };
    expect(
      flowRowDestination(
        codeRunRow({
          id: "flow-row-wrapper-id",
          codeRun: ref,
        }),
      ),
    ).toEqual({
      kind: "focus",
      focus: { kind: "code_run", codeRunId: "cr-real" },
      codeRun: ref,
    });
  });

  it("states no detail for a folded run of CodeRuns — it names no single CodeRun", () => {
    expect(
      flowRowDestination({
        kind: "code_run",
        folded: true,
        id: "folded_code_runs:cr-1:2",
        contextId: "job-1",
        inferenceId: "inf-1",
        sentAt: 10,
        sentAtLabel: "10:02",
        foldedCodeRunCount: 2,
      }),
    ).toBeNull();
  });

  it("states no detail for the three message-shaped kinds, which already render in full", () => {
    const message = eventBase({ id: "m-1" });
    const request = eventBase({
      id: "req-1",
      interactionRequest: {goal_epoch:0,
        intent: "approval",
        title: "Approval needed",
        permissions: [
          {boundaries:[],requirements:[{object:{kind:"execution_environment",instance_id:"instance",context_id:"job-1",boundary:"sandbox",principal_identity:"workspace execution",argv:[]},level:"read_write"}],reason:"shell.exec"},
        ],
        allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
        allow_comment: true,
        comment_placeholder: "",
        approve_label: "Approve",
        always_label: "Always",
        deny_label: "Deny",
      },
    });
    const reply = eventBase({
      id: "res-1",
      interactionResponse: { intent: "approval", decision: "approve", comment: "", rule_changes: [] },
    });
    const rows = [message, request, reply].map(toChannelFlowMessageShapedRow);
    expect(rows.map((row) => row.kind)).toEqual(["message", "interaction", "interaction_reply"]);
    expect(rows.map(flowRowDestination)).toEqual([null, null, null]);
  });
});
