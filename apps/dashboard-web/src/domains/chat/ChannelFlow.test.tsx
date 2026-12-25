// @vitest-environment jsdom

const interactionContext = { contextId: "job-1", api: { rootUrl: () => "https://backend.example", url: (path: string) => path, fetch: globalThis.fetch } };

import { act, type ReactElement } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { ChannelFlow } from "./ChannelFlow";
import { ChannelThread } from "./ChannelThread";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";
import {
  toChannelFlowMessageShapedRow,
  type ChannelFlowCodeRunDetailRow,
  type ChannelFlowRow,
  type FlowRowDestination,
} from "./flowRow";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { formatSpan } from "@/primitives/span";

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

// Full activity is a state the reader reaches by operating the flow's own
// density switch; the component takes no seed for it, so a case that needs
// event-firing rows mounts the real control and presses it the way a reader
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

function codeRunFixture(
  overrides: Partial<ChannelFlowCodeRunDetailRow> & { codeRunId?: string } = {},
): ChannelFlowCodeRunDetailRow {
  const { codeRunId = "cr-1", ...rest } = overrides;
  return {
    kind: "code_run",
    folded: false,
    id: rest.id ?? `code_run:${codeRunId}`,
    number: 1,
    sentAt: 5,
    sentAtLabel: "10:02",
    title: "Inspect workspace state",
    headCallLabel: "work.list()",
    executionMs: 120,
    status: "succeeded",
    origin: "inference",
    wakeKind: "code",
    changes: [{ changeClass: "variables", count: 1 }],
    namespaceChangesRecorded: true,
    codeRun: { context_id: "job-1", inference_id: "inf-1", code_run_id: codeRunId },
    ...rest,
  };
}

function openAllExecutionGroups(container: HTMLElement): void {
  for (const head of Array.from(container.querySelectorAll<HTMLButtonElement>(".step-group-head"))) {
    act(() => {
      head.click();
    });
  }
}

function fullActivityMarkup(element: ReactElement, options: { openGroups?: boolean } = {}): string {
  const container = document.createElement("div");
  const root = createRoot(container);
  act(() => {
    root.render(element);
  });
  pressDensitySwitch(container);
  if (options.openGroups) {
    openAllExecutionGroups(container);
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
        originatingCodeRun: null,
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

  it("excludes code_run rows from conversation-only", () => {
    const rows: ChannelFlowRow[] = [
      toChannelFlowMessageShapedRow(eventBase({ id: "m-1", body: "Hello" })),
      codeRunFixture({ codeRunId: "cr-hidden", title: "Hidden work" }),
    ];
    const markup = renderToStaticMarkup(
      <ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />,
    );
    expect(markup).toContain("Hello");
    expect(markup).not.toContain('data-flow-row-kind="code_run"');
    expect(markup).not.toContain("Hidden work");
  });

  it("does not regress MessageProvenanceFooter's four jumps plus reply", () => {
    const markup = renderToStaticMarkup(
      <ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false}
        canReply
        onJumpToOriginatingCodeRun={() => {}}
        onOpenReceivingInference={() => {}}
        onJumpToWorkItem={() => {}}
        onOpenReplyThread={() => {}}
        onReplyMessage={() => {}}
        rows={[
          toChannelFlowMessageShapedRow(
            eventBase({
              id: "m-1",
              body: "Hello",
              originatingCodeRun: { context_id: "job-1", inference_id: "task-1", code_run_id: "code-run-1" },
              workItemIds: ["work:x:H"],
              runInboxDeliveries: [{ phase: "consumed", contextId: "job-1", inferenceId: "task-9", runFailed: false }],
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
  // Full activity is the whole account, and a run that repeats is stated
  // once with its count rather than transcribed.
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
    // Folded, and saying so: the count is what replaces the five rows.
    expect(markup).toContain('class="fold"');
    expect(markup).toContain("5");
  });

  it("groups adjacent executions under one ExecutionGroup header, collapsed by default, mounting zero rows until opened", () => {
    const rows: ChannelFlowRow[] = [
      codeRunFixture({ codeRunId: "cr-1", sentAt: 1, title: "First step", groupDurationMs: 650 }),
      codeRunFixture({ codeRunId: "cr-2", sentAt: 2, title: "Second step", groupDurationMs: 650 }),
    ];
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    });
    pressDensitySwitch(container);
    const head = container.querySelector<HTMLButtonElement>(".step-group.flow-step-cluster .step-group-head");
    expect(head).not.toBeNull();
    expect(head?.tagName).toBe("BUTTON");
    expect(head?.getAttribute("aria-expanded")).toBe("false");
    expect(container.querySelectorAll('[data-flow-row-kind="code_run"]')).toHaveLength(0);
    act(() => root.unmount());
  });

  it("opens an execution group on click of its header button (native button supports click and Enter/Space)", () => {
    const rows: ChannelFlowRow[] = [
      codeRunFixture({ codeRunId: "cr-1", sentAt: 1, title: "First step" }),
      codeRunFixture({ codeRunId: "cr-2", sentAt: 2, title: "Second step" }),
    ];
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    });
    pressDensitySwitch(container);
    const head = container.querySelector<HTMLButtonElement>(".step-group-head");
    expect(head?.type).toBe("button");
    expect(head?.getAttribute("aria-expanded")).toBe("false");
    act(() => {
      head?.click();
    });
    expect(head?.getAttribute("aria-expanded")).toBe("true");
    expect(container.querySelectorAll('[data-flow-row-kind="code_run"]')).toHaveLength(2);
    act(() => root.unmount());
  });

  it("states the execution group's aggregate status distinctly for ok, running, interrupted, and failed", () => {
    const okMarkup = fullActivityMarkup(
      <ChannelFlow
        interactionContext={interactionContext}
        hideOwnDensitySwitch={false}
        rows={[
          codeRunFixture({ codeRunId: "cr-1", sentAt: 1, status: "succeeded" }),
          codeRunFixture({ codeRunId: "cr-2", sentAt: 2, status: "succeeded" }),
        ]}
      />,
    );
    expect(okMarkup).toContain('data-group-status="ok"');
    expect(okMarkup).toContain("step-group-status is-ok");

    const runningMarkup = fullActivityMarkup(
      <ChannelFlow
        interactionContext={interactionContext}
        hideOwnDensitySwitch={false}
        rows={[
          codeRunFixture({ codeRunId: "cr-1", sentAt: 1, status: "succeeded" }),
          codeRunFixture({ codeRunId: "cr-2", sentAt: 2, status: "running" }),
        ]}
      />,
    );
    expect(runningMarkup).toContain('data-group-status="running"');
    expect(runningMarkup).toContain("step-group-status is-running");
    expect(runningMarkup).toContain("◐");

    const interruptedMarkup = fullActivityMarkup(
      <ChannelFlow
        interactionContext={interactionContext}
        hideOwnDensitySwitch={false}
        rows={[
          codeRunFixture({ codeRunId: "cr-1", sentAt: 1, status: "succeeded" }),
          codeRunFixture({ codeRunId: "cr-2", sentAt: 2, status: "interrupted" }),
        ]}
      />,
    );
    expect(interruptedMarkup).toContain('data-group-status="interrupted"');
    expect(interruptedMarkup).toContain("step-group-status is-interrupted");
    expect(interruptedMarkup).toContain("!");

    const badMarkup = fullActivityMarkup(
      <ChannelFlow
        interactionContext={interactionContext}
        hideOwnDensitySwitch={false}
        rows={[
          codeRunFixture({ codeRunId: "cr-1", sentAt: 1, status: "running" }),
          codeRunFixture({ codeRunId: "cr-2", sentAt: 2, status: "failed" }),
        ]}
      />,
    );
    expect(badMarkup).toContain('data-group-status="bad"');
    expect(badMarkup).toContain("step-group-status is-bad");
    expect(badMarkup).toContain("✕");
  });

  it("renders distinct marks for done, running, interrupted, and failed rows and shows the first error line", () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow
          interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          rows={[
            codeRunFixture({ codeRunId: "cr-ok", sentAt: 1, status: "succeeded", changes: [{ changeClass: "calls", count: 1 }] }),
            codeRunFixture({ codeRunId: "cr-run", sentAt: 2, status: "running", changes: [] }),
            codeRunFixture({ codeRunId: "cr-int", sentAt: 3, status: "interrupted", errorSummary: "Cancelled by operator", changes: [] }),
            codeRunFixture({ codeRunId: "cr-fail", sentAt: 4, status: "failed", errorSummary: "KeyError: 'missing_secret'", changes: [] }),
          ]}
        />,
      );
    });
    pressDensitySwitch(container);
    openAllExecutionGroups(container);
    const rows = Array.from(container.querySelectorAll<HTMLElement>('[data-flow-row-kind="code_run"]'));
    expect(rows).toHaveLength(4);
    expect(rows[0]?.querySelector(".fm.done")?.textContent).toBe("✓");
    expect(rows[0]?.classList.contains("sideeffect")).toBe(false);
    expect(rows[0]?.querySelector('[data-change-class="calls"]')?.getAttribute("data-external-effect")).toBeNull();
    expect(rows[0]?.querySelector('[data-code-run-error="true"]')).toBeNull();

    expect(rows[1]?.getAttribute("data-code-run-running")).toBe("true");
    expect(rows[1]?.querySelector(".fm.now")?.textContent).toBe("◐");

    expect(rows[2]?.getAttribute("data-code-run-interrupted")).toBe("true");
    expect(rows[2]?.querySelector(".fm.interrupted")?.textContent).toBe("!");
    expect(rows[2]?.querySelector('[data-code-run-error="true"]')?.textContent).toBe("Cancelled by operator");

    expect(rows[3]?.getAttribute("data-code-run-failed")).toBe("true");
    expect(rows[3]?.querySelector(".fm.fail")?.textContent).toBe("✕");
    expect(rows[3]?.querySelector('[data-code-run-error="true"]')?.textContent).toBe("KeyError: 'missing_secret'");
    act(() => root.unmount());
  });

  it("marks every row but a group's last with the trailing connector, and marks a standalone CodeRun with none", () => {
    const rows: ChannelFlowRow[] = [
      codeRunFixture({ codeRunId: "cr-solo", sentAt: 1, title: "Standalone" }),
      toChannelFlowMessageShapedRow(eventBase({ id: "m-sep", sentAt: 2, body: "Divider" })),
      codeRunFixture({ codeRunId: "cr-a", sentAt: 3, title: "Group A" }),
      codeRunFixture({ codeRunId: "cr-b", sentAt: 4, title: "Group B" }),
    ];
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    });
    pressDensitySwitch(container);
    openAllExecutionGroups(container);
    const runRows = Array.from(container.querySelectorAll<HTMLElement>('[data-flow-row-kind="code_run"]'));
    expect(runRows).toHaveLength(3);
    expect(runRows[0]?.getAttribute("data-code-run-connects-to-next")).toBeNull();
    expect(runRows[1]?.getAttribute("data-code-run-connects-to-next")).toBe("true");
    expect(runRows[2]?.getAttribute("data-code-run-connects-to-next")).toBeNull();
    act(() => root.unmount());
  });

  it("hides maintenance CodeRuns and distinguishes message, subscription and code wakes", () => {
    const rows: ChannelFlowRow[] = [
      codeRunFixture({ codeRunId: "cr-maint", sentAt: 1, title: "Housekeeping", wakeKind: "maintenance" }),
      codeRunFixture({ codeRunId: "cr-msg", sentAt: 2, title: "Message wake", wakeKind: "message" }),
      codeRunFixture({ codeRunId: "cr-sub", sentAt: 3, title: "Subscription wake", wakeKind: "subscription", origin: "subscription" }),
      codeRunFixture({ codeRunId: "cr-code", sentAt: 4, title: "Code action", wakeKind: "code" }),
    ];
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    });
    pressDensitySwitch(container);
    openAllExecutionGroups(container);
    expect(container.textContent).not.toContain("Housekeeping");
    const origins = Array.from(container.querySelectorAll<HTMLElement>("[data-code-run-origin]")).map(
      (el) => el.dataset.codeRunOrigin,
    );
    expect(origins).toEqual(["message", "subscription", "code"]);
    act(() => root.unmount());
  });

  it("interleaves CodeRun rows with message rows in the given order", () => {
    const rows: ChannelFlowRow[] = [
      toChannelFlowMessageShapedRow(eventBase({ id: "m-1", messageId: "m-1", sentAt: 1, body: "First" })),
      codeRunFixture({ codeRunId: "cr-mid", sentAt: 2, title: "Middle work" }),
      toChannelFlowMessageShapedRow(eventBase({ id: "m-2", messageId: "m-2", sentAt: 3, body: "Second" })),
    ];
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    });
    pressDensitySwitch(container);
    const items = Array.from(container.querySelectorAll<HTMLElement>("[data-chat-message-id], [data-flow-row-kind]"));
    expect(items.map((el) => el.dataset.chatMessageId ?? el.dataset.flowRowKind)).toEqual([
      "m-1",
      "code_run",
      "m-2",
    ]);
    act(() => root.unmount());
  });

  it("states the recorded title, head call and duration on a CodeRun row", () => {
    const markup = fullActivityMarkup(
      <ChannelFlow
        interactionContext={interactionContext}
        hideOwnDensitySwitch={false}
        rows={[
          codeRunFixture({
            title: "Summarize logs",
            headCallLabel: "logs.read()",
            executionMs: 2400,
          }),
        ]}
      />,
    );
    expect(markup).toContain("Summarize logs");
    expect(markup).toContain("logs.read()");
    expect(markup).toContain(formatSpan(2.4));
  });

  it("states absence rather than promoting the head call into the headline", () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow
          interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          rows={[codeRunFixture({ title: null, headCallLabel: "work.create()" })]}
        />,
      );
    });
    pressDensitySwitch(container);
    const headline = container.querySelector<HTMLElement>(".fint");
    const headCall = container.querySelector<HTMLElement>(".fcall");
    expect(headline?.dataset.headlineAbsent).toBe("true");
    expect(headline?.textContent).toBe("Not recorded");
    expect(headCall?.textContent).toBe("work.create()");
    act(() => root.unmount());
  });

  it("marks the external-effect change class distinctly from the others", () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow
          interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          rows={[
            codeRunFixture({
              changes: [
                { changeClass: "variables", count: 2 },
                { changeClass: "functions", count: 1 },
                { changeClass: "handles", count: 1 },
                { changeClass: "operations", count: 3 },
              ],
            }),
          ]}
        />,
      );
    });
    pressDensitySwitch(container);
    expect(container.querySelector(".fs.sideeffect")).not.toBeNull();
    const external = container.querySelectorAll('[data-external-effect="true"]');
    expect(external).toHaveLength(1);
    expect(external[0]?.getAttribute("data-change-class")).toBe("operations");
    expect(container.querySelectorAll(".dl b")).toHaveLength(4);
    act(() => root.unmount());
  });

  it("marks a failed CodeRun with the failure mark", () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow
          interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          rows={[codeRunFixture({ status: "failed" })]}
        />,
      );
    });
    pressDensitySwitch(container);
    const failedRow = container.querySelector('[data-code-run-failed="true"]');
    expect(failedRow).not.toBeNull();
    expect(failedRow?.querySelector(".fm.fail")?.textContent).toBe("✕");
    act(() => root.unmount());
  });

  it("folds a run of silent CodeRuns into one row stating their count, not three rows", () => {
    const rows: ChannelFlowRow[] = [
      codeRunFixture({ codeRunId: "s-1", sentAt: 1, changes: [] }),
      codeRunFixture({ codeRunId: "s-2", sentAt: 2, changes: [] }),
      codeRunFixture({ codeRunId: "s-3", sentAt: 3, changes: [] }),
    ];
    const markup = fullActivityMarkup(
      <ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />,
    );
    expect(markup.match(/data-flow-row-kind="code_run"/g)?.length).toBe(1);
    expect(markup).toContain('class="fold"');
    expect(markup).toContain("3");
  });

  it("does not fold a CodeRun with unrecorded namespace counts, and states that absence on its own row", () => {
    const rows: ChannelFlowRow[] = [
      codeRunFixture({ codeRunId: "u-1", sentAt: 1, changes: [], namespaceChangesRecorded: false }),
      codeRunFixture({ codeRunId: "u-2", sentAt: 2, changes: [], namespaceChangesRecorded: false }),
    ];
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(<ChannelFlow interactionContext={interactionContext} hideOwnDensitySwitch={false} rows={rows} />);
    });
    pressDensitySwitch(container);
    openAllExecutionGroups(container);
    expect(container.querySelectorAll('[data-flow-row-kind="code_run"]')).toHaveLength(2);
    expect(container.querySelectorAll('[data-change-class="unrecorded"]')).toHaveLength(2);
    expect(container.querySelector(".fold")).toBeNull();
    act(() => root.unmount());
  });

  it("renders no unrecorded chip and no empty changes container for a CodeRun recorded as genuinely silent", () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow
          interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          rows={[codeRunFixture({ changes: [], namespaceChangesRecorded: true })]}
        />,
      );
    });
    pressDensitySwitch(container);
    expect(container.querySelector('[data-change-class="unrecorded"]')).toBeNull();
    expect(container.querySelector(".dl")).toBeNull();
    act(() => root.unmount());
  });

  it("shows an affordance that a CodeRun row opens a detail and invokes onOpenDestination on click", () => {
    const onOpenDestination = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow
          interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          onOpenDestination={onOpenDestination}
          rows={[
            codeRunFixture({
              codeRunId: "cr-open",
              codeRun: { context_id: "job-1", inference_id: "inf-42", code_run_id: "cr-open" },
            }),
          ]}
        />,
      );
    });
    pressDensitySwitch(container);
    const row = container.querySelector<HTMLButtonElement>('[data-flow-row-kind="code_run"]');
    expect(row?.tagName).toBe("BUTTON");
    expect(row?.querySelector("[data-flow-row-affordance]")).not.toBeNull();
    act(() => {
      row?.click();
    });
    expect(onOpenDestination).toHaveBeenCalledWith({
      kind: "focus",
      focus: { kind: "code_run", codeRunId: "cr-open" },
      codeRun: { context_id: "job-1", inference_id: "inf-42", code_run_id: "cr-open" },
    });
    act(() => root.unmount());
  });

  it.each([Locale.EN, Locale.ZH_CN] as const)(
    "states each conversation CodeRun and its server-computed group duration in the shared span format of %s",
    (locale) => {
      const previous = getLocale();
      setLocale(locale);
      const container = document.createElement("div");
      const root = createRoot(container);
      try {
        act(() => {
          root.render(
            <ChannelFlow
              interactionContext={interactionContext}
              hideOwnDensitySwitch={false}
              rows={[
                codeRunFixture({ codeRunId: "cr-a", sentAt: 1, executionMs: 120_400, groupDurationMs: 452_400 }),
                codeRunFixture({ codeRunId: "cr-b", sentAt: 2, executionMs: 332_000, groupDurationMs: 452_400 }),
              ]}
            />,
          );
        });
        pressDensitySwitch(container);
        expect(container.querySelector(".step-group-head")?.textContent ?? "").toContain(formatSpan(452.4));
        openAllExecutionGroups(container);
        expect(container.textContent ?? "").toContain(formatSpan(120.4));
        expect(container.textContent ?? "").toContain(formatSpan(332));
      } finally {
        act(() => root.unmount());
        setLocale(previous);
      }
    },
  );

  it("omits group duration in the header when the server did not compute groupDurationMs (no browser arithmetic)", () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => {
      root.render(
        <ChannelFlow
          interactionContext={interactionContext}
          hideOwnDensitySwitch={false}
          rows={[
            codeRunFixture({ codeRunId: "cr-a", sentAt: 1, sentAtLabel: "10:02", executionMs: 1_500, groupDurationMs: null }),
            codeRunFixture({ codeRunId: "cr-b", sentAt: 2, sentAtLabel: "10:03", executionMs: 2_500, groupDurationMs: null }),
          ]}
        />,
      );
    });
    pressDensitySwitch(container);
    const meta = container.querySelector(".step-group-meta")?.textContent ?? "";
    expect(meta).toBe("10:02");
    expect(meta).not.toContain(formatSpan(4));
    act(() => root.unmount());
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
  const firing: ChannelFlowRow = { kind: "event_firing", folded: false, id: "ef-1", activityId: "act-1", sentAt: 6, sentAtLabel: "10:06", subscriptionId: "sub-1", subscriptionLabel: "Nightly rebuild", outcome: "succeeded", cadence: false };

  it("is a single sliding control, not a pair of buttons, and toggles both densities", async () => {
    const rows: ChannelFlowRow[] = [
      toChannelFlowMessageShapedRow(eventBase({ id: "m-1", body: "Hello" })),
      firing,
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
    expect(container.querySelector('[data-flow-row-kind="event_firing"]')).toBeNull();
    expect(switches[0].getAttribute("aria-checked")).toBe("false");

    await act(async () => {
      (switches[0] as HTMLButtonElement).click();
    });

    expect(container.querySelector('[data-flow-row-kind="event_firing"]')).not.toBeNull();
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
    originatingCodeRun: null,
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

  it("opens a CodeRun by its focus key without any list having to hold it", () => {
    const onOpenDestination = vi.fn();
    const { container, root } = render(
      [
        codeRunFixture({
          codeRunId: "cr-direct",
          codeRun: { context_id: "job-1", inference_id: null, code_run_id: "cr-direct" },
        }),
      ],
      onOpenDestination,
    );
    const row = container.querySelector<HTMLButtonElement>('[data-flow-row-kind="code_run"]');
    expect(row?.tagName).toBe("BUTTON");
    act(() => {
      row?.click();
    });
    expect(onOpenDestination).toHaveBeenCalledWith({
      kind: "focus",
      focus: { kind: "code_run", codeRunId: "cr-direct" },
      codeRun: { context_id: "job-1", inference_id: null, code_run_id: "cr-direct" },
    });
    act(() => root.unmount());
  });

  it("shows the one affordance on every openable kind, and on no other", () => {
    const { container, root } = render(
      [codeRunFixture({ codeRunId: "cr-aff" }), firingRow, spawnRowFixture],
      () => {},
    );
    for (const kind of ["code_run", "event_firing", "spawn"]) {
      expect(
        container.querySelector(`[data-flow-row-kind="${kind}"] [data-flow-row-affordance]`),
      ).not.toBeNull();
    }
    act(() => root.unmount());
  });

  // INV-FRD-004: absence of the affordance is the state. A folded row stands in
  // for several recorded entities and names none of them, so there is nothing to
  // open and nothing to promise.
  it("renders a folded CodeRun run and a folded firing group as not-controls with no affordance", () => {
    const { container, root } = render(
      [
        {
          kind: "code_run",
          folded: true,
          id: "folded_code_runs:cr-1:3",
          contextId: "job-1",
          inferenceId: "inf-1",
          sentAt: 10,
          sentAtLabel: "10:00",
          foldedCodeRunCount: 3,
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
    const { container, root } = render([firingRow, spawnRowFixture]);
    expect(container.querySelectorAll("button[data-flow-row-kind]")).toHaveLength(0);
    expect(container.querySelectorAll("[data-flow-row-kind]")).toHaveLength(2);
    expect(container.querySelector("[data-flow-row-affordance]")).toBeNull();
    act(() => root.unmount());
  });

  // A control inside a control is unreachable in the order a reader expects, and
  // HTML forbids the nesting outright.
  it("nests no second control inside an openable row", () => {
    const { container, root } = render([firingRow, spawnRowFixture], () => {});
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
