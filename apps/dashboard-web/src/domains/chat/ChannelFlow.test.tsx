// @vitest-environment jsdom

const interactionContext = { contextId: "job-1", api: { rootUrl: () => "https://backend.example", url: (path: string) => path, fetch: globalThis.fetch } };

import { act, type ReactElement } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { untilObserved } from "@/__tests__/observedUpdate";
import { expectSharedSpan } from "@/__tests__/sharedDuration";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { ChannelFlow } from "./ChannelFlow";
import { ChannelThread } from "./ChannelThread";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import {
  toChannelFlowMessageShapedRow,
  type ChannelFlowRow,
  type ChannelFlowStepDetailRow,
  type FlowRowDestination,
} from "./flowRow";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { url: (path: string) => path },
  }),
}));

function eventBase(overrides: Partial<ChannelChatEventViewModel>): ChannelChatEventViewModel {
  return { interactionOwner: { context_id: "job-1", run_id: "run-1" },
    attachments: [],
    body: "",
    id: "msg-1",
    kind: "agent",
    messageKind: "message",
    replyParent: null,
    replyToMessageId: null,
    interactionRequest: null,
    interactionResponse: null,
    senderAvatarLabel: "P",
    senderKey: "task:planner",
    senderKind: "task",
    senderName: "Planner",
    senderSourceLabel: null,
    sentAt: 1,
    sentAtLabel: "Jun 23, 10:00",
    originatingStep: null,
    runInboxDeliveries: [],
    workItemIds: [],
    tagLabel: null,
    channel: "channel:group:planning",
    messageId: "msg-1",
    ...overrides,
    interactionLifecycle: overrides.interactionLifecycle ?? (
      overrides.interactionRequest
        ? {
            state: "awaiting_response",
            delivery_id: "",
            provider_message_id: "",
            error: null,
          }
        : null
    ),
  };
}

function stepRow(overrides: Partial<ChannelFlowStepDetailRow>): ChannelFlowStepDetailRow {
  return { kind: "step",
folded: false,
id: "flow-step-9",
stepIdx: 9,
sentAt: 20,
sentAtLabel: "12:45",
intentSummary: "选出受这次改动影响的测试。",
headCallLabel: "receipt = await shell.run(...)",
executionMs: 242_000,
status: "completed",
mode: "normal",
origin: "code",
changes: [],
namespaceChangesRecorded: true,
...overrides,
step: { context_id: "job-1", run_id: "task-1", step_id: "step-9" } };
}

// Full activity is a state the reader reaches by operating the flow's own
// density switch; the component takes no seed for it, so a case that needs step
// or event-firing rows mounts the real control and presses it the way a reader
// does, rather than being handed the state it is asserting about.
function pressDensitySwitch(container: HTMLElement): void {
  const control = container.querySelector<HTMLButtonElement>('[role="switch"]');
  if (control === null) {
    throw new Error("Expected the flow to render its density switch.");
  }
  act(() => {
    control.click();
  });
}

function fullActivityMarkup(element: ReactElement): string {
  const container = document.createElement("div");
  const root = createRoot(container);
  act(() => {
    root.render(element);
  });
  pressDensitySwitch(container);
  const markup = container.innerHTML;
  act(() => root.unmount());
  return markup;
}

// A run of Steps draws its Steps only once the reader opens it, so a case about
// the Steps inside a run opens every run the way a reader does.
function openedFullActivityMarkup(element: ReactElement): string {
  const container = document.createElement("div");
  const root = createRoot(container);
  act(() => {
    root.render(element);
  });
  pressDensitySwitch(container);
  for (const head of Array.from(container.querySelectorAll<HTMLButtonElement>(".step-group-head"))) {
    act(() => {
      head.click();
    });
  }
  const markup = container.innerHTML;
  act(() => root.unmount());
  return markup;
}

describe("ChannelFlow — conversation-only parity", () => {
  it("renders an agent message identically to ChannelThread's own markup", () => {
    const event = eventBase({ body: "Planner replied." });
    const threadMarkup = renderToStaticMarkup(<ChannelThread interactionContext={interactionContext} events={[event]} />);
    const flowMarkup = renderToStaticMarkup(
      <ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={[toChannelFlowMessageShapedRow(event)]} />,
    );
    // The message-shaped row delegates to the exact function ChannelThread itself
    // calls (`renderMessageThreadRow`), so the one `chat-thread-row` element the
    // reader sees must be byte-identical in both surfaces — parsed and compared
    // as DOM rather than by string slicing, since `ChannelFlow` wraps its list in
    // extra chrome (the density switch) that `ChannelThread` never had.
    const threadDoc = document.implementation.createHTMLDocument("");
    threadDoc.body.innerHTML = threadMarkup;
    const flowDoc = document.implementation.createHTMLDocument("");
    flowDoc.body.innerHTML = flowMarkup;
    const threadRow = threadDoc.body.querySelector(".chat-thread-row");
    const flowRow = flowDoc.body.querySelector(".chat-thread-row");
    expect(flowRow?.outerHTML).toBe(threadRow?.outerHTML);
    expect(flowRow?.outerHTML).toContain("Planner replied.");
  });

  it("still renders an interaction card for a request row (row kind: interaction)", () => {
    const event = eventBase({
      id: "req-1",
      messageId: "req-1",
      interactionRequest: {goal_epoch:0,
        intent: "approval",
        title: "Approval needed",
        permissions: [{boundaries:[],requirements:[{object:{kind:"execution_environment",instance_id:"instance",context_id:"job-1",boundary:"sandbox",principal_identity:"workspace execution",argv:[]},level:"read_write"}],reason:"shell.exec"}],
        allow_always: true, allow_task: true, scope_options: [], always_allow: [], blocks: [], waits_for_decision: true,
        allow_comment: true,
        comment_placeholder: "",
        approve_label: "Approve",
        always_label: "Always",
        deny_label: "Deny",
      },
    });
    const markup = renderToStaticMarkup(
      <ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={[toChannelFlowMessageShapedRow(event)]} />,
    );
    expect(markup).toContain("chat-bubble--interaction");
    expect(markup).toContain("shell.exec");
  });

  it("still renders an interaction-reply card and folds a duplicate response (row kind: interaction_reply)", () => {
    const request = eventBase({
      id: "input-request",
      messageId: "input-request",
      interactionRequest: {
        intent: "collect_input",
        title: "Release details",
        body: "Record the release destination.",
        fields: [{ key: "region", label: "Deployment region", description: "", required: true, multiline: false, default: "" }],
        submit_label: "",
      },
    });
    const response = eventBase({
      id: "input-response",
      messageId: "input-response",
      kind: "user",
      replyToMessageId: "input-request",
      senderName: "You",
      senderAvatarLabel: "Y",
      interactionResponse: {
        intent: "collect_input",
        answers: [{ field_key: "region", value: "eu-west" }],
        rejected: false,
        comment: "Use the EU region",
      },
    });
    const rows = [request, response].map(toChannelFlowMessageShapedRow);
    expect(rows.map((row) => row.kind)).toEqual(["interaction", "interaction_reply"]);
    const markup = renderToStaticMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    expect(markup).toContain("eu-west");
  });

  it("excludes step rows from conversation-only, matching row_kinds_absent: [step]", () => {
    const rows: ChannelFlowRow[] = [
      toChannelFlowMessageShapedRow(eventBase({ id: "m-1", body: "Hello" })),
      stepRow({}),
    ];
    const markup = renderToStaticMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    expect(markup).not.toContain('data-flow-row-kind="step"');
    expect(markup).toContain("Hello");
  });

  it("keeps a spawned Context in conversation-only and leaves the firing out of it", () => {
    const rows: ChannelFlowRow[] = [
      toChannelFlowMessageShapedRow(eventBase({ id: "m-1", body: "Hello" })),
      {
        kind: "spawn",
        id: "spawn-1",
        sentAt: 5,
        sentAtLabel: "10:05",
        spawnedContextId: "task-2",
        spawnedContextLabel: "Verify contract",
        originatingStep: null,
      },
      {
        kind: "event_firing",
        folded: false,
        id: "ef-1",
        activityId: "act-1",
        sentAt: 6,
        sentAtLabel: "10:06",
        subscriptionId: "sub-1",
        subscriptionLabel: "Nightly rebuild",
        outcome: "succeeded",
        cadence: false,
      },
    ];
    const markup = renderToStaticMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    expect(markup).toContain('data-flow-row-kind="spawn"');
    expect(markup).toContain("Created Verify contract");
    expect(markup).toContain("Verify contract");
    expect(markup).not.toContain("Task");
    // A subscription reaching its hour is the clock, not a correspondent.
    expect(markup).not.toContain('data-flow-row-kind="event_firing"');
    expect(markup).not.toContain("Nightly rebuild");
  });

  // The defect this collapsing closes: a five-minute heartbeat firing twenty
  // times must not render as twenty identical rows burying everything else
  // (`foldCadenceFlowEventFirings`, flowRow.ts). Firings only appear in full
  // activity now, so that is the density this has to hold in.
  it("collapses a recurring subscription's fires into one folded row stating the real count", () => {
    const rows: ChannelFlowRow[] = [
      toChannelFlowMessageShapedRow(eventBase({ id: "m-1", body: "Hello" })),
      ...Array.from({ length: 20 }, (_, index) => ({
        kind: "event_firing" as const,
        folded: false as const,
        id: `ef-${index}`,
        activityId: `act-${index}`,
        sentAt: index * 300_000,
        sentAtLabel: `10:${String(index).padStart(2, "0")}`,
        subscriptionId: "sub-heartbeat",
        subscriptionLabel: "定时: 每 5m",
        outcome: "succeeded" as const,
        cadence: true,
      })),
    ];
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    expect(markup.match(/data-flow-row-kind="event_firing"/g)?.length).toBe(1);
    expect(markup).toContain('class="fold"');
    expect(markup).toContain("20");
  });

  it("does not collapse a non-cadence subscription's repeated fires in full activity — each stays its own row", () => {
    const rows: ChannelFlowRow[] = [
      {
        kind: "event_firing",
        folded: false,
        id: "ef-1",
        activityId: "act-1",
        sentAt: 1,
        sentAtLabel: "10:00",
        subscriptionId: "cron-1",
        subscriptionLabel: "Nightly rebuild",
        outcome: "succeeded",
        cadence: false,
      },
      {
        kind: "event_firing",
        folded: false,
        id: "ef-2",
        activityId: "act-2",
        sentAt: 2,
        sentAtLabel: "10:01",
        subscriptionId: "cron-1",
        subscriptionLabel: "Nightly rebuild",
        outcome: "succeeded",
        cadence: false,
      },
    ];
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    expect(markup.match(/data-flow-row-kind="event_firing"/g)?.length).toBe(2);
  });

  it("does not regress MessageProvenanceFooter's four jumps plus reply", () => {
    const markup = renderToStaticMarkup(
      <ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        canReply
        onJumpToOriginatingStep={() => {}}
        onJumpToReceivingStep={() => {}}
        onJumpToWorkItem={() => {}}
        onOpenReplyThread={() => {}}
        onReplyMessage={() => {}}
        rows={[
          toChannelFlowMessageShapedRow(
            eventBase({
              id: "m-1",
              body: "Hello",
              originatingStep: { context_id: "job-1", run_id: "task-1", step_id: "step-1" },
              workItemIds: ["work:x:H"],
              runInboxDeliveries: [{ phase: "consumed", stepId: "step-2", contextId: "job-1", runId: "task-9", runFailed: false }],
            }),
          ),
        ]}
      />,
    );
    expect(markup).toContain("chat-bubble-nav");
    expect(markup).toContain("chat-bubble-reply");
  });
});

describe("ChannelFlow — full activity", () => {
  it("groups adjacent execution steps under one StepGroup header, collapsed by default, mounting no Step until opened", () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          rows={[
            stepRow({ id: "s-1", changes: [{ changeClass: "variables", count: 1 }] }),
            stepRow({ id: "s-2", changes: [{ changeClass: "operations", count: 2 }] }),
          ]}
        />,
      );
    });
    pressDensitySwitch(container);
    const head = container.querySelector<HTMLButtonElement>(".step-group.flow-step-cluster .step-group-head");
    if (head === null) {
      throw new Error("Expected a StepGroup header for the run.");
    }
    // Collapsed by default — the approved StepGroup design's own resting
    // state (`chat.flow.step.executionCluster` states the count on the
    // header). A collapsed run is its header alone.
    expect(head.getAttribute("aria-expanded")).toBe("false");
    expect(head.querySelector(".step-group-title")?.textContent).toBe("Execution · 2 steps");
    expect(container.querySelectorAll('[data-flow-row-kind="step"]')).toHaveLength(0);
    act(() => {
      head.click();
    });
    expect(container.querySelectorAll('[data-flow-row-kind="step"]')).toHaveLength(2);
    act(() => root.unmount());
  });

  it("opens a StepGroup on a click of its own header row", () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          rows={[
            stepRow({ id: "s-1", changes: [{ changeClass: "variables", count: 1 }] }),
            stepRow({ id: "s-2", changes: [{ changeClass: "operations", count: 2 }] }),
          ]}
        />,
      );
    });
    pressDensitySwitch(container);
    const head = container.querySelector<HTMLElement>(".step-group-head");
    if (head === null) {
      throw new Error("Expected a StepGroup with a clickable header.");
    }
    act(() => {
      head.click();
    });
    expect(head.getAttribute("aria-expanded")).toBe("true");
    act(() => root.unmount());
  });

  // A run with any failed Step states the group's own aggregate status as
  // "bad" (rust ✗) — the same rule a Timeline block's own miniature header
  // reduces its own Steps through (`stepGroupStatus`, `StepGroup.tsx`).
  it("states the StepGroup's aggregate status as bad when any Step in the run failed", () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          rows={[
            // Non-empty `changes` on both rows so neither is folded away as
            // a silent step (`foldSilentFlowSteps`, invoked from
            // `filterFlowRowsByDensity`) — this test is about the group's
            // own aggregate status, not about folding.
            stepRow({
              id: "s-1",
              status: "completed",
              changes: [{ changeClass: "variables", count: 1 }],
            }),
            stepRow({
              id: "s-2",
              status: "failed",
              changes: [{ changeClass: "operations", count: 1 }],
            }),
          ]}
        />,
      );
    });
    pressDensitySwitch(container);
    const status = container.querySelector(".step-group-status");
    act(() => root.unmount());
    expect(status?.className).toContain("is-bad");
  });

  // Reproduces the connector-overshoot bug: the mark|connector line
  // (`.fs::before`) must render only where a run has a next row to reach
  // toward. A run's rows mix `<div>` and `<button>` (one tag per row,
  // depending on whether it opens a detail), so CSS `:last-of-type` cannot
  // tell a run's real last row from merely this tag's last row —
  // `connectsToNextRow` is threaded down explicitly instead.
  it("marks every row but a run's last with the trailing connector, and marks a standalone step with none", () => {
    // `foldCadenceFlowEventFirings` re-sorts every visible row by `sentAt`
    // (chronological order across kinds), so the rows below carry ascending
    // `sentAt` matching their intended order rather than the helpers' shared
    // defaults, which would otherwise all collide on one instant.
    const markup = openedFullActivityMarkup(
      <ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        rows={[
          stepRow({ id: "s-1", sentAt: 10, changes: [{ changeClass: "variables", count: 1 }] }),
          stepRow({ id: "s-2", sentAt: 11, changes: [{ changeClass: "operations", count: 2 }] }),
          stepRow({ id: "s-3", sentAt: 12, changes: [{ changeClass: "handles", count: 1 }] }),
          toChannelFlowMessageShapedRow(eventBase({ id: "m-1", sentAt: 13, body: "Interrupts the run" })),
          stepRow({ id: "s-4", sentAt: 14, changes: [{ changeClass: "variables", count: 1 }] }),
        ]}
      />,
    );
    // s-1 and s-2 each have a following row in the three-step cluster; s-3
    // closes it and s-4 stands alone after the message — neither has a
    // following row in its own run, so exactly two rows carry the mark.
    expect(markup.match(/data-step-connects-to-next="true"/g)?.length).toBe(2);
  });

  it("hides maintenance steps and distinguishes mailbox wakes from code actions", () => {
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        rows={[
          stepRow({ id: "maintenance", intentSummary: "compact", mode: "maintenance" }),
          stepRow({ id: "wake", intentSummary: "answer inbox", origin: "mailbox" }),
        ]}
      />);
    expect(markup).not.toContain("compact");
    expect(markup).toContain('data-step-origin="mailbox"');
    expect(markup).not.toContain('data-step-origin="code"');
  });
  // Full activity is the whole account, and a run that repeats is stated
  // once with its count rather than transcribed — the same treatment a run of
  // silent Steps already gets in this density.
  it("folds a recurring run into one row in full activity", () => {
    const rows: ChannelFlowRow[] = Array.from({ length: 5 }, (_, index) => ({
      kind: "event_firing" as const,
      folded: false as const,
      id: `ef-${index}`,
      activityId: `act-${index}`,
      sentAt: index * 300_000,
      sentAtLabel: `10:0${index}`,
      subscriptionId: "sub-heartbeat",
      subscriptionLabel: "定时: 每 5m",
      outcome: "succeeded" as const,
      cadence: true,
    }));
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    expect(markup.match(/data-flow-row-kind="event_firing"/g)?.length).toBe(1);
    // Folded, and saying so: the count is what replaces the five rows, the
    // same way a run of silent Steps is replaced by its own count.
    expect(markup).toContain('class="fold"');
    expect(markup).toContain("5");
  });


  it("interleaves step rows with message rows, in the given order", () => {
    const rows: ChannelFlowRow[] = [
      toChannelFlowMessageShapedRow(eventBase({ id: "m-1", body: "Before" })),
      stepRow({ id: "s-1" }),
      toChannelFlowMessageShapedRow(eventBase({ id: "m-2", body: "After", sentAt: 30 })),
    ];
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    });
    pressDensitySwitch(container);
    const kinds = Array.from(container.querySelectorAll("[data-flow-row-kind], [data-chat-message-id]")).map(
      (el) => el.getAttribute("data-flow-row-kind") ?? "message",
    );
    expect(kinds).toEqual(["message", "step", "message"]);
    act(() => root.unmount());
  });

  it("states the recorded intent line, head call and duration on a step row", () => {
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        rows={[stepRow({ intentSummary: "选出受这次改动影响的测试。", headCallLabel: "receipt = await shell.run(...)", executionMs: 242_000 })]}
      />);
    expect(markup).toContain("选出受这次改动影响的测试。");
    expect(markup).toContain("receipt = await shell.run(...)");
  });

  it("states absence rather than promoting the head call into the headline", () => {
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        rows={[stepRow({ intentSummary: null, headCallLabel: "receipt = await shell.run(...)" })]}
      />);
    expect(markup).toContain('data-headline-absent="true"');
    expect(markup).not.toContain('data-headline-absent="true"receipt');
    // The head call is still shown, just never in the headline's place.
    expect(markup).toContain("receipt = await shell.run(...)");
  });

  it("marks the external-effect change class distinctly from the others", () => {
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        rows={[
          stepRow({
            changes: [
              { changeClass: "variables", count: 1 },
              { changeClass: "operations", count: 1 },
              { changeClass: "handles", count: 1 },
            ],
          }),
        ]}
      />);
    expect(markup).toContain('data-change-class="operations" data-external-effect="true"');
    expect(markup).toContain('data-change-class="variables"');
    expect(markup).not.toContain('data-change-class="variables" data-external-effect="true"');
  });

  it("marks a failed step with the failure mark", () => {
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={[stepRow({ status: "failed" })]} />);
    expect(markup).toContain('data-step-failed="true"');
    expect(markup).toContain("✕");
  });

  it("folds a run of silent steps into one row stating their count, not three rows", () => {
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        rows={[
          stepRow({ id: "s-1", changes: [] }),
          stepRow({ id: "s-2", changes: [] }),
          stepRow({ id: "s-3", changes: [] }),
        ]}
      />);
    expect(markup.match(/data-flow-row-kind="step"/g)?.length).toBe(1);
    expect(markup).toContain("3 steps");
  });

  // The correctness gap this change closes: a Step with an empty `changes`
  // array reads as "changed nothing" only when its namespace counts were
  // actually recorded. Without that distinction this Step would fold into
  // the same "nothing changed" summary as the genuinely silent run above —
  // a false claim about a Step the runtime recorded before the count existed.
  it("does not fold a step with unrecorded namespace counts, and states that absence on its own row", () => {
    const markup = openedFullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        rows={[
          stepRow({ id: "s-1", changes: [], namespaceChangesRecorded: false }),
          stepRow({ id: "s-2", changes: [], namespaceChangesRecorded: false }),
        ]}
      />);
    // Two leaves remain independently rendered inside the adjacent execution
    // cluster. Clustering is layout; it must not turn unknown changes into a
    // folded "nothing changed" claim.
    expect(markup.match(/data-flow-row-kind="step"/g)?.length).toBe(2);
    expect(markup).toContain("Execution · 2 steps");
    expect(markup).not.toContain("nothing changed");
    expect(markup).toContain('data-change-class="unrecorded"');
    expect(markup).toContain("Not recorded");
  });

  it("renders no unrecorded chip and no empty changes container for a step recorded as genuinely silent", () => {
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        rows={[stepRow({ id: "s-1", changes: [], namespaceChangesRecorded: true })]}
      />);
    expect(markup).not.toContain('data-change-class="unrecorded"');
    expect(markup).not.toContain("flow-step-row-changes");
  });

  it("shows an affordance that a step row opens a detail", () => {
    const markup = fullActivityMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} onOpenDestination={() => {}} rows={[stepRow({})]} />);
    expect(markup).toContain('data-flow-row-affordance="true"');
  });

  it("opens the step's own detail through onOpenDestination when the row is activated", async () => {
    const onOpenDestination = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
          onOpenDestination={onOpenDestination}
          rows={[stepRow({ stepIdx: 9 })]}
        />,
      );
    });
    pressDensitySwitch(container);
    await act(async () => {
      container.querySelector<HTMLButtonElement>('[data-flow-row-kind="step"]')?.click();
    });
    expect(onOpenDestination).toHaveBeenCalledWith({ kind: "focus", focus: { kind: "step", stepId: "step-9" }, step: { context_id: "job-1", run_id: "task-1", step_id: "step-9" } });
    await act(async () => root.unmount());
  });
});

describe("ChannelFlow processing status", () => {
  it.each([
    ["decision", "Needs your decision"],
  ] as const)("renders the %s status", (processingState, label) => {
    const host = document.createElement("div");
    host.innerHTML = renderToStaticMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch processingState={processingState} rows={[]} />);
    expect(host.querySelector('[role="status"]')?.textContent).toContain(label);
    if (processingState === "decision") expect(host.querySelectorAll('[role="status"] .loading-indicator')).toHaveLength(0);
  });
  it.each(["sending", "working"] as const)("keeps %s activity in the shell instead of adding a conversation status row", (processingState) => {
    const host = document.createElement("div");
    host.innerHTML = renderToStaticMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch processingState={processingState} rows={[]} />);
    expect(host.querySelector(".agent-processing-indicator")).toBeNull();
  });
});

describe("FlowDensitySwitch", () => {
  it("is a single sliding control, not a pair of buttons, and toggles both densities", async () => {
    const rows: ChannelFlowRow[] = [
      toChannelFlowMessageShapedRow(eventBase({ id: "m-1", body: "Hello" })),
      stepRow({}),
    ];
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => {
      root.render(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    });

    const switches = container.querySelectorAll('[role="switch"]');
    expect(switches).toHaveLength(1);
    // Exactly one control carries the density state — never a second element (a
    // pair of toggle buttons) standing in for the other position.
    expect(container.querySelectorAll("[data-density]").length).toBe(1);
    expect(container.querySelector('[data-flow-row-kind="step"]')).toBeNull();
    expect(switches[0].getAttribute("aria-checked")).toBe("false");

    await act(async () => {
      (switches[0] as HTMLButtonElement).click();
    });

    expect(container.querySelector('[data-flow-row-kind="step"]')).not.toBeNull();
    expect(container.querySelectorAll('[role="switch"]')[0].getAttribute("aria-checked")).toBe(
      "true",
    );

    await act(async () => root.unmount());
  });
});

// Every row that names a destination is a control that returns its own focus;
// a row with no destination is not interactive.
describe("ChannelFlow — a row opens what it names", () => {
  function render(rows: ChannelFlowRow[], onOpenDestination?: (destination: FlowRowDestination) => void) {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} onOpenDestination={onOpenDestination} rows={rows} />,
      );
    });
    // Event-firing rows are absent from conversation-only, so this reads the
    // flow at the density a reader switches it to before any of them is there.
    pressDensitySwitch(container);
    return { container, root };
  }

  const firingRow: ChannelFlowRow = {
    kind: "event_firing",
    folded: false,
    id: "event_firing:act-1",
    activityId: "act-1",
    sentAt: 6,
    sentAtLabel: "10:06",
    subscriptionId: "sub-1",
    subscriptionLabel: "Nightly rebuild",
    outcome: "succeeded",
    cadence: false,
  };

  const spawnRowFixture: ChannelFlowRow = {
    kind: "spawn",
    id: "spawn:task-2",
    sentAt: 5,
    sentAtLabel: "10:05",
    spawnedContextId: "task-2",
    spawnedContextLabel: "Verify contract",
    originatingStep: null,
  };

  it("opens the fire the event row names, by its own activity id", () => {
    const onOpenDestination = vi.fn();
    const { container, root } = render([firingRow], onOpenDestination);
    const row = container.querySelector<HTMLButtonElement>('[data-flow-row-kind="event_firing"]');
    expect(row?.tagName).toBe("BUTTON");
    act(() => {
      row?.click();
    });
    expect(onOpenDestination).toHaveBeenCalledWith({ kind: "focus", focus: { kind: "event", eventId: "sub-1", activityId: "act-1" } });
    act(() => root.unmount());
  });

  // A spawn row names a Task, so activating it hands back that Task — a scope
  // to move to, not a focus to open over the page.
  it("hands back the spawned Task itself when the spawn row is activated", () => {
    const onOpenDestination = vi.fn();
    const { container, root } = render([spawnRowFixture], onOpenDestination);
    const row = container.querySelector<HTMLButtonElement>('[data-flow-row-kind="spawn"]');

    expect(row?.tagName).toBe("BUTTON");
    act(() => {
      row?.click();
    });
    expect(onOpenDestination).toHaveBeenCalledWith({ kind: "context", contextId: "task-2" });
    act(() => root.unmount());
  });

  it("opens a Step by its focus key without any list having to hold it", () => {
    const onOpenDestination = vi.fn();
    const { container, root } = render(
      [stepRow({ stepIdx: 9 })],
      onOpenDestination,
    );
    act(() => {
      container.querySelector<HTMLButtonElement>('[data-flow-row-kind="step"]')?.click();
    });
    expect(onOpenDestination).toHaveBeenCalledWith({ kind: "focus", focus: { kind: "step", stepId: "step-9" }, step: { context_id: "job-1", run_id: "task-1", step_id: "step-9" } });
    act(() => root.unmount());
  });

  it("shows the one affordance on every openable kind, and on no other", () => {
    const { container, root } = render(
      [firingRow, spawnRowFixture, stepRow({})],
      () => {},
    );
    for (const kind of ["event_firing", "spawn", "step"]) {
      expect(
        container.querySelector(`[data-flow-row-kind="${kind}"] [data-flow-row-affordance]`),
      ).not.toBeNull();
    }
    act(() => root.unmount());
  });

  // INV-FRD-004: absence of the affordance is the state. A folded row stands in
  // for several recorded entities and names none of them, so there is nothing to
  // open and nothing to promise.
  it("renders a folded run and a folded firing group as not-controls with no affordance", () => {
    const { container, root } = render(
      [
        {
          kind: "step",
          folded: true,
          id: "folded:flow-step-1",
          contextId: "job-1", runId: "task-1",
          sentAt: 10,
          sentAtLabel: "10:00",
          foldedStepCount: 3,
        },
        {
          kind: "event_firing",
          folded: true,
          id: "folded_event_firing:sub-1:ef-9",
          sentAt: 11,
          sentAtLabel: "10:01",
          subscriptionId: "sub-1",
          subscriptionLabel: "Heartbeat",
          foldedFiringCount: 4,
          spanStartAt: 1,
          spanStartAtLabel: "09:00",
        },
      ],
      () => {},
    );
    expect(container.querySelectorAll("button[data-flow-row-kind]")).toHaveLength(0);
    expect(container.querySelector("[data-flow-row-affordance]")).toBeNull();
    act(() => root.unmount());
  });

  // FRD-010: a host that cannot open a detail renders no dead control. Passing no
  // callback is that host's whole statement.
  it("renders every row as not-a-control when the host cannot open a detail", () => {
    const { container, root } = render([firingRow, spawnRowFixture, stepRow({})]);
    expect(container.querySelectorAll("button[data-flow-row-kind]")).toHaveLength(0);
    expect(container.querySelectorAll("[data-flow-row-kind]")).toHaveLength(3);
    expect(container.querySelector("[data-flow-row-affordance]")).toBeNull();
    act(() => root.unmount());
  });

  // A control inside a control is unreachable in the order a reader expects, and
  // HTML forbids the nesting outright.
  it("nests no second control inside an openable row", () => {
    const { container, root } = render([firingRow, spawnRowFixture, stepRow({})], () => {});
    for (const row of container.querySelectorAll("button[data-flow-row-kind]")) {
      expect(row.querySelector("button")).toBeNull();
    }
    act(() => root.unmount());
  });
});

it("gives a waiting phase no capsule and a decision its capsule", () => {
  const render = (processingState: "waiting" | "decision") => {
    const host = document.createElement("div");
    host.innerHTML = renderToStaticMarkup(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch processingState={processingState} rows={[]} />);
    return host.querySelectorAll(".agent-processing-indicator").length;
  };
  expect(render("waiting")).toBe(0);
  expect(render("decision")).toBe(1);
});

it.each([Locale.EN, Locale.ZH_CN])("states each conversation Step and its run in the shared span format of %s", async (locale) => {
  const initial = getLocale();
  setLocale(locale);
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    act(() => {
      root.render(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={[stepRow({ id: "brief", stepIdx: 1, executionMs: 400, changes: [{ changeClass: "variables", count: 1 }] }), stepRow({ id: "long", stepIdx: 2, executionMs: 452_000, changes: [{ changeClass: "variables", count: 1 }] })]} />);
    });
    pressDensitySwitch(container);
    for (const head of Array.from(container.querySelectorAll<HTMLButtonElement>(".step-group-head"))) act(() => { head.click(); });
    await vi.waitFor(() => expect(container.querySelectorAll(".fr .frt:nth-child(2)")).toHaveLength(2), untilObserved);
    const [brief, long] = [...container.querySelectorAll(".fr .frt:nth-child(2)")].map((node) => node.textContent ?? "");
    expectSharedSpan(brief ?? "", 0.4);
    expectSharedSpan(long ?? "", 452);
    expectSharedSpan(container.querySelector(".step-group-head")?.textContent ?? "", 452.4);
  } finally {
    act(() => root.unmount());
    setLocale(initial);
  }
});
