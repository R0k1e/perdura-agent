// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { untilObserved } from "@/__tests__/observedUpdate";
import { expectSharedSpan } from "@/__tests__/sharedDuration";
import { formatSpan } from "@/primitives/span";
import { setPreferredTimeZone } from "@/primitives/timeFormat";
import {
  DashboardStepFullContextView,
  type DashboardRunStepDetailView,
  type DashboardRunStepView,
  type DashboardWorkspaceEvidenceViewOutput,
} from "@/generated/ui/schemas";
import { StepDetailBody, type StepDetailPaneKey } from "./StepDetailBody";
import { StepRecordedFileTouches } from "./StepRecordedFileTouches";

const queryState = vi.hoisted(() => ({
  evidence: null as DashboardWorkspaceEvidenceViewOutput | null,
  context: null as DashboardStepFullContextView | null,
  contextError: false,
  contextLoading: false,
  detail: null as DashboardRunStepDetailView | null,
}));

vi.mock("@/app/workspaceStore", () => ({
  useWorkspaceStore: () => vi.fn(),
}));


function RecordedStepFixture({ step, pane = "records", onOpenHandle, onOpenVariable, onOpenWorkItem }: { step: DashboardRunStepView; pane?: StepDetailPaneKey; onOpenHandle?: (path: string) => void; onOpenVariable?: (path: string) => void; onOpenWorkItem?: (id: string) => void }) {
  return <StepDetailBody connectionId="remote" pane={pane} onPaneChange={() => undefined} step={step} onOpenHandle={onOpenHandle} onOpenVariable={onOpenVariable} onOpenWorkItem={onOpenWorkItem} recordedFileTouches={queryState.evidence === null ? null : <StepRecordedFileTouches activity={queryState.evidence} onOpenFile={() => undefined} />} detailQuery={{ data: queryState.detail ?? undefined, isLoading: false }} exactContextQuery={{ data: queryState.context === null ? undefined : DashboardStepFullContextView.parse(queryState.context), isLoading: queryState.contextLoading, isError: queryState.contextError }} />;
}

const step: DashboardRunStepView = {
  step_id: "step-7",
  context_id: "context-1",
  run_id: "run-1",
  step_seq: 7,
  agent_summary: "Inspect the exact prompt.",
  status: "completed",
  error: null,
  input_tokens: 610,
  output_tokens: 144,
  inference_ms: 230,
  exec_ms: 18,
  settled_at: 1770000001,
  admitted_at: 1770000000,
  work_item_transitions: [],
  tool_calls: [],
};

const exactContext: DashboardStepFullContextView = {
  context_id: "context-1",
  run_id: "run-1",
  step_id: "step-7",
  step_seq: 7,
  availability: "available",
  unavailable_reason: null,
  operation_id: "operation-7",
  operation_phase: "request_committed",
  operation_outcome: null,
  model_id: "gpt-test",
  parser_version: "2",
  capabilities: [
    {
      kind: "skill",
      name: "calibrate",
      description: "Calibrate one frame.",
      state: "active",
    },
  ],
  // Every kind here is one a producer emits: the runtime's own built-ins, and
  // the open kinds a declared Data Plane surface contributes -- which is what
  // "job_overview", "locale_policy", "deadlines" and "active_skills" are. The
  // retired built-ins they replaced (job, language, skills, work) named no
  // producer at all (DEAD-SECTION-KIND-001).
  data_plane_sections: [
    { kind: "variables", title: "Variables", body: "attempts: 2", placement: "state" },
    { kind: "job_overview", title: "Job", body: "name: Demo job", placement: "definition" },
    { kind: "locale_policy", title: "Language", body: "locale: en-US", placement: "definition" },
    {
      kind: "deadlines",
      title: "Deadlines",
      body: "code_program_timeout_seconds=600",
      placement: "definition",
    },
    {
      kind: "code_history",
      title: "Code History",
      body: "```python\n# Step 42 | succeeded\nresult = 42\n```",
      placement: "definition",
    },
    { kind: "context", title: "Me", body: "name: Recorded context", placement: "definition" },
    { kind: "active_skills", title: "Skills", body: "- calibrate: flat-field the frame", placement: "definition" },
    { kind: "instructions", title: "Instructions", body: "Answer in the user's language.", placement: "state" },
    { kind: "memory_index", title: "Memory Index", body: "## memory\n- notes.md", placement: "definition" },
  ],
  memory_root: "shared/memory",
  mailbox_items: [
    {
      index: 0,
      message: {
        meta: {
          message_id: "wake-1",
          name: "communication.message_posted",
          source: {
            kind: "runtime",
            component_id: "test:history",
            content_authority: "runtime",
          },
          authority: "runtime",
          at: "2026-02-02T10:40:00+08:00",
          reply_to: null,
          caused_by: null,
        },
        data: { text: "Current runtime notices" },
        guide: [],
        memory: [],
      },
      display_at: "2026-02-02T10:40:00+08:00",
    },
  ],
  full_context: [
    {
      role: "system",
      content: "Static instructions",
      tool_calls: [],
      tool_call_id: null,
    },
    {
      role: "user",
      content: "Current Data Plane\n\nCurrent runtime notices",
      tool_calls: [],
      tool_call_id: null,
    },
  ],
};

describe("StepDetailBody", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    queryState.evidence = { context_id: "context-1", run_id: "run-1", step_id: "step-7", cursor: "cursor", observed_at: 1770000002, touched_files: [], touched_file_count: 0, touched_files_truncated: false, captured_changes: [] };
    queryState.context = exactContext;
    queryState.contextError = false;
    queryState.contextLoading = false;
    queryState.evidence = { ...queryState.evidence!, ...{
        touched_files: [],
        touched_file_count: 0,
        touched_files_truncated: false,
        observed_at: 1770000002,
      } };
      queryState.detail = {
      decision_operation_id: "operation-7",
      status: "completed",
      agent_summary: "Writing the result.",
      canonical_code: "print('done')\n",
      terminal_error: null,
      text_output: {
        text: "head\n\n── 12 characters omitted from display ──\n\ntail",
        total_characters: 32,
        omitted_characters: 12,
      },

    };
  });

  afterEach(() => {
    setLocale(Locale.EN);
    setPreferredTimeZone(null);
    document.body.innerHTML = "";
  });

  async function renderInspector(
    stepOverride: DashboardRunStepView = step,
    // Run details unless a test reads another pane.
    pane: StepDetailPaneKey = "records",
    // Undefined by default: the observation section renders only when both are supplied.
    handlers: {
      onOpenHandle?: (publicPath: string) => void;
      onOpenVariable?: (publicPath: string) => void;
    } = {},
  ) {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RecordedStepFixture
          onOpenHandle={handlers.onOpenHandle}
          onOpenVariable={handlers.onOpenVariable}
          pane={pane}
          step={stepOverride}
        />,
      );
    });
    return { container, root };
  }

  async function toggle(details: HTMLDetailsElement) {
    await act(async () => {
      details.open = true;
      details.dispatchEvent(new Event("toggle"));
    });
  }

  it("renders the same complete evidence from supplied recorded projections", async () => {
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<StepDetailBody connectionId="remote" pane="records" onPaneChange={() => undefined} recordedFileTouches={null} step={step}
      detailQuery={{ data: queryState.detail ?? undefined, isLoading: false }}
      exactContextQuery={{ data: DashboardStepFullContextView.parse(exactContext), isLoading: false, isError: false }} />));
    expect(container.querySelector(".step-mailbox")?.textContent).toContain("1 messages");
    expect(container.querySelector(".step-detail-code")?.textContent).toContain("print('done')");
    expect(container.querySelector(".step-identity")).not.toBeNull();
    await act(async () => root.unmount());
  });

  it("renders the same exact context in every recorded panel", async () => {
    const { container, root } = await renderInspector();
    expect(container.querySelector(".step-mailbox")?.textContent).toContain("1 messages");

    // Messages received stay open: each is a card of its own.
    const mailbox = container.querySelector(".step-mailbox");
    expect(mailbox?.tagName).toBe("SECTION");
    expect(mailbox?.querySelectorAll(".step-message")).toHaveLength(1);
    expect(mailbox?.textContent).toContain("Current runtime notices");

    // The recorded prompt reads with the two engine identifiers, behind the
    // diagnostics disclosure they share: all three answer whether this record
    // still reads the way it was written.
    const fullContext = container.querySelector<HTMLDetailsElement>(".step-full-context-card");
    expect(fullContext).not.toBeNull();
    await toggle(fullContext!);
    expect(container.querySelectorAll(".step-exact-context-message")).toHaveLength(2);

    await act(async () => root.unmount());
  });

  // The namespace this Step held is read on the Data Plane page, at whichever
  // Step the reader picks. This page reads what the Step did.
// PROMPT-TAIL-011, APPEND-011: the state segment's form and its recorded
  // reason label the observation section, read from the recorded snapshot's
  // own state_form/state_full_reason fields -- never parsed from a
  // `[State @ Step N]` heading, which this fixture never even carries.
  it("labels a full state segment with its recorded reason beside the sections the model was sent", async () => {
    queryState.context = {
      ...exactContext,
      state_form: "full",
      state_full_reason: "no_anchor",
    };
    const { container, root } = await renderInspector(step, "records", {
      onOpenHandle: () => undefined,
      onOpenVariable: () => undefined,
    });

    expect(container.querySelector(".step-full-context-card .step-context-state-form")?.textContent).toBe("Full state — no retained anchor");

    await act(async () => root.unmount());
  });

  // A changes form is what the marks on the held rows already state.
  it.each([["changes"], [null]] as const)("states no separate state form for a %s segment", async (form) => {
    queryState.context = { ...exactContext, state_form: form, state_full_reason: null };
    const { container, root } = await renderInspector(step, "records", {
      onOpenHandle: () => undefined,
      onOpenVariable: () => undefined,
    });
    expect(container.querySelectorAll(".step-context-state-form, .step-observation-state-form")).toHaveLength(0);
    await act(async () => root.unmount());
  });

  it("groups same-day lifecycle times under one date with aligned 24-hour values", async () => {
    setPreferredTimeZone("Asia/Shanghai");
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RecordedStepFixture
          step={{
            ...step,
            admitted_at: Date.parse("2026-08-12T19:09:47+08:00") / 1000,
            settled_at: Date.parse("2026-08-12T19:09:50+08:00") / 1000,
          }}
        />,
      );
    });

    expect(container.querySelector(".step-run-meta [data-step-time='started']")?.textContent).toBe("19:09:47");
    const recorded = container.querySelector("[data-step-time='admitted']")?.closest("dd");
    expect(recorded?.textContent?.match(/Aug 12/g)).toHaveLength(1);
    expect(recorded?.querySelector("[data-step-time='admitted']")?.textContent).toBe("19:09:47");
    expect(recorded?.querySelector("[data-step-time='settled']")?.textContent).toBe("19:09:50");

    await act(async () => root.unmount());
  });

  it("localizes the Maintenance mode badge in the Simplified Chinese locale", async () => {
    setLocale(Locale.ZH_CN);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(<RecordedStepFixture step={{ ...step, mode: "maintenance" }} />);
    });

    expect(container.querySelector(".step-mode-badge")?.textContent).toBe("维护");
    expect(container.querySelector(".step-mode-badge")?.textContent).not.toBe("Maintenance");

    await act(async () => root.unmount());
  });

// The Agent's sentence about the Step belongs where the Step is named, not
  // beside the code it happens to precede: it describes the whole Step.
  it.each([
    ["failed", "Parser rejected the generation."],
    ["error", "Provider request failed."],
  ] as const)(
    "states a %s Step's terminal error first in the right pane, and no code for one that ran none",
    async (status, summary) => {
      queryState.detail = {
        decision_operation_id: "operation-7",
        status,
        agent_summary: null,
        canonical_code: null,
        terminal_error: {
          category: "execution_failed",
          summary,
          location: "step-7",
        },
      };
      const { container, root } = await renderInspector(step, "output");
      const output = container.querySelector(".step-detail-output");
      expect(output?.firstElementChild?.getAttribute("role")).toBe("alert");
      expect(output?.firstElementChild?.textContent).toContain(summary);
      expect(container.querySelector(".step-detail-code .code-block")).toBeNull();
      await act(async () => root.unmount());
    },
  );

  it("states a failed model request's technical facts with the Step's failure", async () => {
    const modelFailure = { code: "transport_failed", category: "transport", cause_type: "httpx.RemoteProtocolError", cause: "peer closed connection without sending complete message body", status: 502, elapsed_ms: 59910.3, calls: 3, upstream: "HTTP 502 bad gateway" } as const;
    queryState.detail = {
      decision_operation_id: "operation-7",
      status: "error",
      agent_summary: null,
      canonical_code: null,
      terminal_error: { category: "execution_failed", summary: "The model request failed.", location: "step-7", model_failure: modelFailure },
    };
    const { container, root } = await renderInspector(step, "output");
    const details = container.querySelector(".step-detail-failure details")?.textContent ?? "";
    for (const fact of ["transport_failed", modelFailure.cause_type, modelFailure.cause, "502", formatSpan(59.9103), "3", modelFailure.upstream]) expect(details).toContain(fact);
    await act(async () => root.unmount());
  });

  it("shows exact Mailbox and Provider roles without semantic or scope labels", async () => {
    const { container, root } = await renderInspector();
    expect(container.textContent).toContain("Current runtime notices");

    await toggle(container.querySelector<HTMLDetailsElement>(".step-full-context-card")!);
    const labels = [...container.querySelectorAll(".step-exact-context-message__labels code")].map(
      (node) => node.textContent,
    );
    expect(labels).toEqual(["system", "user"]);
    expect(container.textContent).toContain("Static instructions");
    expect(container.textContent).not.toContain("Control Plane");
    expect(container.textContent).not.toContain("Conversation");
    expect(container.textContent).not.toContain("Task Tools");

    await act(async () => root.unmount());
  });

  it("renders an Agent-visible Message's four sections in the order the Agent read them", async () => {
    queryState.context = {
      ...exactContext,
      mailbox_items: [
        {
          index: 0,
          message: {
            meta: {
              message_id: "wake-1",
              name: "communication.message_posted",
              source: {
                kind: "endpoint",
                endpoint_id: "endpoint-dashboard-1",
              },
              authority: "user",
              at: "2026-02-02T10:40:00+08:00",
              reply_to: null,
              caused_by: null,
            },
            data: { text: "Can you inspect calibration?" },
            guide: ["Read the newest calibration path.", "Report the selected frame."],
            memory: [
              {
                path: "memory/calibration-convention",
                title: "Calibration convention",
                excerpt: "Use the newest dark-frame path.",
                context_id: "source-memory",
                score: 0.873,
                tags: ["calibration", "okf"],
              },
            ],
          },
          display_at: "Mon 2026-02-02 10:40:00 +08",
        },
        {
          index: 1,
          message: {
            meta: {
              message_id: "wake-2",
              name: "task.resumed",
              source: { kind: "runtime", component_id: "test:history", content_authority: "runtime" as const },
              authority: "runtime",
              at: "2026-02-02T10:40:01+08:00",
              reply_to: null,
              caused_by: null,
            },
            data: {},
            guide: [],
            memory: [],
          },
          display_at: "Mon 2026-02-02 10:40:01 +08",
        },
      ],
    };
    const { container, root } = await renderInspector();

    const items = container.querySelectorAll(".step-message");
    expect(items).toHaveLength(2);
    expect(items[0]?.textContent).toContain("communication.message_posted");
    expect(items[0]?.textContent).toContain("endpoint-dashboard-1");
    expect(items[0]?.textContent).toContain("10:40:00");
    expect(items[0]?.textContent).toContain("Can you inspect calibration?");
    expect(items[0]?.textContent).toContain("Report the selected frame.");
    expect(items[0]?.textContent).toContain("Calibration convention");
    expect(items[0]?.textContent).toContain("wake-1");
    // A Message reads as a Message: who sent it, what kind it is and when it
    // arrived, then its four parts in the order the Agent reads them. `meta` is
    // one of those parts and is always carried, so the head states three more
    // beside it here.
    expect(items[0]?.querySelector(".step-message-from")?.textContent).toBe(
      "endpoint-dashboard-1",
    );
    expect(items[0]?.querySelector(".step-message-role")?.textContent).toBe(
      "communication.message_posted",
    );
    expect(items[0]?.querySelector(".step-message-time")?.textContent).toBe(
      "10:40:00",
    );
    expect(items[0]?.classList.contains("step-record-row")).toBe(true);
    const recordedTime = items[0]?.querySelector<HTMLTimeElement>(".step-message-time");
    expect(recordedTime?.dateTime).toBe("2026-02-02T10:40:00+08:00");
    expect(recordedTime?.getAttribute("data-tooltip")).toBe("2026-02-02T10:40:00+08:00");
    expect(items[0]?.querySelector(".step-message-parts")?.textContent).toBe("4 parts");
    const sections = [
      ...(items[0]?.querySelectorAll(".step-message-field-label") ?? []),
    ].map((node) => node.textContent);
    expect(sections).toEqual(["meta", "data", "guide", "memory"]);
    const metaValues = items[0]?.querySelectorAll(".step-message-field:first-child .recorded-value-row");
    expect([...(metaValues ?? [])].find((row) => row.textContent?.includes("message_id"))?.textContent).toContain("wake-1");
    // The payload is named values, not the tree its transport nests them in.
    const values = [...(items[0]?.querySelectorAll(".step-message-field:nth-child(2) .recorded-value-row") ?? [])].map(
      (node) => [
        node.querySelector(".recorded-value-key")?.textContent,
        node.querySelector(".recorded-value")?.textContent,
      ],
    );
    expect(values).toEqual([["text", "Can you inspect calibration?"]]);
    expect(items[0]?.textContent).not.toContain('{"name"');
    expect(items[0]?.textContent).not.toContain("data[0]");

    // A Message carrying nothing but its own identity says so and draws no
    // empty row for the three parts it does not carry.
    expect(items[1]?.querySelector(".step-message-parts")?.textContent).toBe("1 parts");
    const barePart = [...(items[1]?.querySelectorAll(".step-message-field-label") ?? [])].map(
      (node) => node.textContent,
    );
    expect(barePart).toEqual(["meta"]);

    await act(async () => root.unmount());
  });

  it("previews a Message's payload in one line, and draws none when it carries nothing", async () => {
    queryState.context = {
      ...exactContext,
      mailbox_items: [
        {
          index: 0,
          message: {
            meta: {
              message_id: "wake-1",
              name: "communication.message_posted",
              source: { kind: "endpoint", endpoint_id: "endpoint-dashboard-1" },
              authority: "user",
              at: "2026-02-02T10:40:00+08:00",
              reply_to: null,
              caused_by: null,
            },
            // The first string the payload records, by position and not by the
            // name over it: no key is privileged, so no payload shape is
            // assumed of a Message.
            data: { channel: "me.dashboard", text: "Are you there?" },
            guide: [],
            memory: [],
          },
          display_at: "2026-02-02T10:40:00+08:00",
        },
        {
          index: 1,
          message: {
            meta: {
              message_id: "wake-2",
              name: "task.resumed",
              source: { kind: "runtime", component_id: "test:history", content_authority: "runtime" as const },
              authority: "runtime",
              at: "2026-02-02T10:40:01+08:00",
              reply_to: null,
              caused_by: null,
            },
            // No prose: the one value the payload is about stands in for it,
            // read exactly as the opened Message reads it.
            data: { attempts: 12000, settled: false },
            guide: [],
            memory: [],
          },
          display_at: "2026-02-02T10:40:01+08:00",
        },
        {
          index: 2,
          message: {
            meta: {
              message_id: "wake-3",
              name: "task.progressed",
              source: { kind: "runtime", component_id: "test:history", content_authority: "runtime" as const },
              authority: "runtime",
              at: "2026-02-02T10:40:02+08:00",
              reply_to: null,
              caused_by: null,
            },
            // Neither prose nor a scalar: what the payload is made of.
            data: { transitions: [{ to: "completed" }], work_item: { id: "wi_3a10" } },
            guide: [],
            memory: [],
          },
          display_at: "2026-02-02T10:40:02+08:00",
        },
        {
          index: 3,
          message: {
            meta: {
              message_id: "wake-4",
              name: "task.resumed",
              source: { kind: "runtime", component_id: "test:history", content_authority: "runtime" as const },
              authority: "runtime",
              at: "2026-02-02T10:40:03+08:00",
              reply_to: null,
              caused_by: null,
            },
            data: {},
            guide: [],
            memory: [],
          },
          display_at: "2026-02-02T10:40:03+08:00",
        },
        {
          index: 4,
          message: {
            meta: {
              message_id: "wake-5",
              name: "communication.message_posted",
              source: { kind: "runtime", component_id: "test:history", content_authority: "runtime" as const },
              authority: "runtime",
              at: "2026-02-02T10:40:04+08:00",
              reply_to: null,
              caused_by: null,
            },
            // A posted message carries its prose one level down.
            data: { content: { kind: "text", text: "Count the errors per service." }, parent_preview: null },
            guide: [],
            memory: [],
          },
          display_at: "2026-02-02T10:40:04+08:00",
        },
      ],
    };
    const { container, root } = await renderInspector();

    const items = container.querySelectorAll(".step-message");
    expect(items).toHaveLength(5);
    const previews = [...items].map(
      (item) => item.querySelector(".step-message-preview")?.textContent ?? null,
    );
    expect(previews).toEqual([
      "me.dashboard",
      "12,000",
      "transitions, work_item",
      // A Message carrying no payload draws no preview line rather than an
      // empty one.
      null,
      "Count the errors per service.",
    ]);
    // The preview is derived for the head and is no part of the Message: the
    // payload itself is still read through the `data` part below it.
    const firstValues = [...(items[0]?.querySelectorAll(".step-message-field:nth-child(2) .recorded-value-row") ?? [])].map(
      (node) => [
        node.querySelector(".recorded-value-key")?.textContent,
        node.querySelector(".recorded-value")?.textContent,
      ],
    );
    expect(firstValues).toEqual([
      ["channel", "me.dashboard"],
      ["text", "Are you there?"],
    ]);

    await act(async () => root.unmount());
  });

  it("shows a recall hit's tags as classification, and nothing when it has none", async () => {
    queryState.context = {
      ...exactContext,
      mailbox_items: [
        {
          index: 0,
          message: {
            meta: {
              message_id: "wake-2",
              name: "communication.message_posted",
              source: { kind: "endpoint", endpoint_id: "endpoint-dashboard-1" },
              authority: "user",
              at: "2026-02-02T10:40:00+08:00",
              reply_to: null,
              caused_by: null,
            },
            data: { text: "Can you inspect calibration?" },
            guide: [],
            memory: [
              {
                path: "memory/calibration-convention",
                title: "Calibration convention",
                excerpt: "Use the newest dark-frame path.",
                context_id: "source-memory",
                score: 0.873,
                tags: ["okf", "calibration"],
              },
              {
                path: "work/projects/perdura/okf-gaps",
                title: "OKF gaps",
                excerpt: "Nothing classifies this one.",
                context_id: "source-memory",
                score: 0.512,
                tags: [],
              },
            ],
          },
          display_at: "2026-02-02T10:40:00+08:00",
        },
      ],
    };
    const { container, root } = await renderInspector();

    const hits = container.querySelectorAll(".step-message-memory-list article");
    expect(hits).toHaveLength(2);
    // Tags are shown in the order the hit carries them, and each one is a chip
    // rather than a run of text, so a reader sees classification and not prose.
    const tagRows = hits[0]?.querySelectorAll(".step-message-memory-tags .chip") ?? [];
    expect([...tagRows].map((node) => node.textContent)).toEqual(["okf", "calibration"]);
    expect(hits[0]?.textContent).toContain("Use the newest dark-frame path.");
    // An untagged hit shows no tag row at all, rather than an empty one.
    expect(hits[1]?.querySelector(".step-message-memory-tags")).toBeNull();
    expect(hits[1]?.textContent).toContain("OKF gaps");

    await act(async () => root.unmount());
  });

  it("reports unavailable structured Mailbox without a flattened fallback", async () => {
    queryState.context = {
      ...exactContext,
      mailbox_items: null,
    };
    const { container, root } = await renderInspector();

    expect(container.querySelector(".step-message")).toBeNull();
    expect(container.textContent).toContain("Structured Mailbox is unavailable");
    expect(
      container.querySelector(".step-mailbox")?.textContent,
    ).not.toContain("Current runtime notices");

    await act(async () => root.unmount());
  });

  // The prose the runtime assembled for THIS Step — Job, Language, Deadlines,
  // Task, Instructions, Skills — is what the Agent was actually told, and Step
  // Detail already owns the read it comes from. It is read per Step here, not
  // at whichever Step happened to be newest.
  it("renders this Step's own assembled prose sections", async () => {
    const { container, root } = await renderInspector();

    const assembly = container.querySelector(".step-assembly");
    expect(assembly).not.toBeNull();
    const heads = Array.from(
      assembly!.querySelectorAll(".data-plane-section-fold-head"),
    ).map((head) => head.textContent ?? "");
    expect(heads.map((head) => head.split(/\d/)[0]?.trim())).toEqual([
      "Capabilities",
      "Job",
      "Language",
      "Deadlines",
      "Me",
      "Skills",
      "Instructions",
    ]);

    const body = assembly!.textContent ?? "";
    expect(body).toContain("skill calibrate [active]: Calibrate one frame.");
    expect(body).toContain("name: Demo job");
    expect(body).toContain("locale: en-US");
    // The effective deadline this Step ran under, exactly as recorded.
    expect(body).toContain("code_program_timeout_seconds=600");
    expect(body).toContain("name: Recorded context");
    expect(body).toContain("calibrate: flat-field the frame");
    expect(body).toContain("Answer in the user's language.");

    // Sections that already have their own renderer are not re-rendered here:
    // Code History and the Memory Index are read as recorded entries and as
    // bundles, and the live namespace is the observation section's.
    expect(body).not.toContain("# Step 42");
    expect(body).not.toContain("notes.md");
    expect(body).not.toContain("attempts: 2");

    await act(async () => root.unmount());
  });

  it("states an unavailable assembly instead of the flattened prompt text", async () => {
    queryState.context = {
      ...exactContext,
      data_plane_sections: null,
    };
    const { container, root } = await renderInspector();

    const assembly = container.querySelector(".step-assembly");
    expect(assembly?.textContent).toContain(
      "Structured assembled text is unavailable",
    );
    // The verbatim Provider prompt is never borrowed to stand in for it.
    expect(assembly?.textContent).not.toContain("Current Data Plane");
    expect(assembly?.textContent).not.toContain("Static instructions");

    await act(async () => root.unmount());
  });

  it("does not add Wake navigation to a matching Mailbox card", async () => {
    const withWakeAndMailbox: DashboardRunStepView = {
      ...step,
      wake_trigger: {
        categories: ["im"],
        inputs: [
          {
            message_id: "wake-1",
            category: "im",
            sender: "user",
            preview: "Can you also fix the dark-frame path?",
          },
        ],
      },
    };
    queryState.context = {
      ...exactContext,
      mailbox_items: [
        {
          index: 0,
          message: {
            meta: {
              message_id: "wake-1",
              name: "communication.message_posted",
              source: {
                kind: "runtime",
                component_id: "test:history",
                content_authority: "runtime",
              },
              authority: "runtime",
              at: "2026-02-02T10:40:00+08:00",
              reply_to: null,
              caused_by: null,
            },
            data: { text: "Can you also fix the dark-frame path?" },
            guide: [],
            memory: [],
          },
          display_at: "2026-02-02T10:40:00+08:00",
        },
      ],
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RecordedStepFixture
          step={withWakeAndMailbox}
        />,
      );
    });

    const jumpChip = container.querySelector<HTMLButtonElement>(".step-wake-jump-chip");
    expect(jumpChip).toBeNull();
    const mailboxItem = container.querySelector<HTMLDetailsElement>("#mailbox-item-0");
    // The block itself reads at rest; the individual Message does not, so the
    // jump has to open that one and reach it.
    expect(container.querySelector("#step-mailbox-card")).toBeNull();
    expect(mailboxItem?.open).toBe(false);

    expect(mailboxItem?.open).toBe(false);

    await act(async () => root.unmount());
  });

  it("renders a plain message id, not a jump chip, when no mailbox item matches", async () => {
    const withUnmatchedWake: DashboardRunStepView = {
      ...step,
      wake_trigger: {
        categories: ["im"],
        inputs: [
          {
            message_id: "wake-orphan",
            category: "im",
            sender: "user",
            preview: "Can you also fix the dark-frame path?",
          },
        ],
      },
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RecordedStepFixture
          step={withUnmatchedWake}
        />,
      );
    });

    expect(container.querySelector(".step-wake-jump-chip")).toBeNull();
    expect(container.querySelector(".step-wake-trigger")).toBeNull();

    await act(async () => root.unmount());
  });

  it("renders typed unavailable and load-error states inline", async () => {
    queryState.context = {
      ...exactContext,
      availability: "unavailable",
      unavailable_reason: "agent_prompt_snapshot_not_recorded",
      operation_id: null,
      operation_phase: null,
      operation_outcome: null,
      data_plane_sections: null,
      mailbox_items: null,
      full_context: [],
    };
    const unavailable = await renderInspector();
    await toggle(
      unavailable.container.querySelector<HTMLDetailsElement>(".step-mailbox")!,
    );
    expect(unavailable.container.textContent).toContain(
      "Mailbox is unavailable: agent prompt snapshot was not recorded.",
    );
    await act(async () => unavailable.root.unmount());

    queryState.context = null;
    queryState.contextError = true;
    const failed = await renderInspector();
    expect(failed.container.textContent).toContain("Mailbox could not be loaded.");
    await act(async () => failed.root.unmount());
  });

  it("renders layout loading and exact empty states inline", async () => {
    queryState.context = null;
    queryState.contextLoading = true;
    const loading = await renderInspector();
    expect(loading.container.textContent).toContain("Loading mailbox");
    await act(async () => loading.root.unmount());

    queryState.contextLoading = false;
    queryState.context = {
      ...exactContext,
      data_plane_sections: [],
      mailbox_items: [],
      full_context: [],
    };
    const empty = await renderInspector();
    expect(empty.container.textContent).toContain("The recorded Mailbox is empty.");
    await act(async () => empty.root.unmount());
  });

  it("shows the retry attempt only past the first try", async () => {
    const retry: DashboardRunStepView = { ...step, attempt: 2 };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(<RecordedStepFixture step={retry} />);
    });
    expect(container.querySelector(".step-attempt-badge")?.textContent).toContain("2");
    await act(async () => root.unmount());

    const firstTry = document.createElement("div");
    document.body.appendChild(firstTry);
    const firstTryRoot = createRoot(firstTry);
    await act(async () => {
      firstTryRoot.render(<RecordedStepFixture step={step} />);
    });
    expect(firstTry.querySelector(".step-attempt-badge")).toBeNull();
    await act(async () => firstTryRoot.unmount());
  });

  it("keeps every tool invocation a card that opens to its own payloads and source line", async () => {
    queryState.context = {
      ...exactContext,
      work_items: [{
        active_wait: null,
        done_when: ["The prices are compared."],
        goal: "Compare prices",
        phase: "active",
        work_item_id: "work:compare-prices:job-1",
      }],
    };
    const onOpenWorkItem = vi.fn();
    const withTools: DashboardRunStepView = {
      ...step,
      tool_calls: [
        {
          invocation_key: "op-1",
          name: "browser.goto",
          status: "succeeded",
          args_excerpt:
            '{"target":{"channel":"me.dashboard","payload":{"confirm":true,"ids":[1,2]}}}',
          result_excerpt: '{"title": "Widget"}',
          source_line: 2,
          duration_ms: 820,
          error_summary: null,
          outcome_certainty: "terminal_result",
        },
        {
          invocation_key: "op-2",
          name: "browser.goto",
          status: "failed",
          args_excerpt: '{"url": "https://b.example/p/7"}',
          result_excerpt: "null",
          source_line: 2,
          duration_ms: 640,
          error_summary: "navigation timed out",
          outcome_certainty: "terminal_result",
        },
        {
          invocation_key: "op-3",
          name: "db.write",
          status: "outcome_unknown",
          args_excerpt: '{"table": "runs"}',
          result_excerpt: "null",
          duration_ms: 400,
          error_summary: null,
          outcome_certainty: "may_have_run",
        },
      ],
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RecordedStepFixture
          onOpenWorkItem={onOpenWorkItem}
          step={withTools}
        />,
      );
    });

    const activity = container.querySelector(".step-tool-calls");
    expect(activity?.querySelector(".step-run-heading")?.firstChild?.textContent).toBe("Tool calls");
    expect(activity?.querySelector(".step-run-heading small")?.textContent).toContain("3 calls");

    // One card per call, in recorded order, each naming the tool it called.
    // Two calls of one tool are two cards and never one merged tally.
    const invocations = container.querySelectorAll<HTMLElement>(".step-tool-card");
    expect(invocations).toHaveLength(3);
    const press = async (card: HTMLElement | undefined) => act(async () => card?.querySelector<HTMLButtonElement>(".step-tool-card-main")?.click());
    expect([...invocations].map((card) => card.querySelector(".step-tool-card-main")?.getAttribute("aria-expanded"))).toEqual(["false", "false", "false"]);
    expect(
      [...invocations].map((call) => call.querySelector(".step-tool-call-name")?.textContent),
    ).toEqual(["browser.goto", "browser.goto", "db.write"]);
    expect(activity?.querySelector(".step-tool-call-outcome.is-unknown")).not.toBeNull();

    const failed = invocations[1];
    expect(failed?.querySelector(".step-tool-call-line")?.textContent).toBe("line 2");
    await press(failed);
    expect(failed?.textContent).toContain("https://b.example/p/7");
    // One call, three parts: what it was given, what came back, and how it
    // failed — the error is part of the call, not a note appended to it.
    const parts = [...(failed?.querySelectorAll(".step-tool-card-excerpts > span") ?? [])].map((node) => node.textContent);
    expect(parts).toEqual(["args", "result"]);
    expect(failed?.querySelector(".step-tool-call-error")?.textContent).toBe(
      "navigation timed out",
    );
    // The operator does not read a payload by its size.
    expect(failed?.textContent).not.toContain("32 B");

    // An excerpt that is still whole JSON reads as the value it carries, not
    // as the JSON it travelled as.
    const failedRows = [...(failed?.querySelectorAll(".recorded-value-row") ?? [])].map(
      (node) => [
        node.querySelector(".recorded-value-key")?.textContent,
        node.querySelector(".recorded-value")?.textContent,
      ],
    );
    expect(failedRows).toEqual([["url", "https://b.example/p/7"]]);
    expect(failed?.textContent).not.toContain('{"url"');
    expect(failed?.querySelector(".step-tool-call-raw-excerpt")).toBeNull();

    // A call that did not fail has no error part.
    const succeeded = invocations[0];
    await press(succeeded);
    expect(succeeded?.querySelector(".step-tool-call-error")).toBeNull();
    const succeededArgs = succeeded?.querySelector(".step-tool-card-excerpts");
    expect(succeededArgs?.querySelectorAll(".recorded-value-nest").length).toBeGreaterThan(1);
    expect(succeededArgs?.textContent).toContain("target");
    expect(succeededArgs?.textContent).toContain("payload");
    expect(succeededArgs?.textContent).toContain("true");

    await act(async () => root.unmount());
  });


  it("counts full-context characters by Unicode code point", async () => {
    queryState.context = {
      ...exactContext,
      full_context: [{ role: "user", content: "😀a", tool_calls: [], tool_call_id: null }],
    };
    const { container, root } = await renderInspector();
    const fullContext = container.querySelector<HTMLDetailsElement>(".step-full-context-card");
    expect(fullContext).not.toBeNull();
    await toggle(fullContext!);
    expect(
      fullContext?.querySelector(".step-exact-context-message__chars")?.textContent,
    ).toContain("2 chars");
    await act(async () => root.unmount());
  });

  it("renders a payload the recording cut exactly once without a redundant sentence", async () => {
    const withCutPayload: DashboardRunStepView = {
      ...step,
      tool_calls: [
        {
          invocation_key: "op-1",
          name: "channel.send",
          status: "succeeded",
          // The projection bounds a payload server-side, so what survives is a
          // fragment of JSON rather than JSON.
          args_excerpt: '{"body": "Publish the launch brief once the fin',
          result_excerpt: '{"message_id": "msg_9c41f0"}',
          source_line: null,
          duration_ms: 12,
          error_summary: null,
          outcome_certainty: "terminal_result",
        },
      ],
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RecordedStepFixture
          step={withCutPayload}
        />,
      );
    });
    const call = container.querySelector<HTMLElement>(".step-tool-card")!;
    await act(async () => call.querySelector<HTMLButtonElement>(".step-tool-card-main")?.click());

    const [args, result] = [...call.querySelectorAll(".step-tool-card-excerpts > :not(span)")];
    // Nothing is repaired and nothing is dropped: the excerpt's embedded
    // omission marker is the only truncation statement.
    expect(args?.textContent).toBe(
      '{"body": "Publish the launch brief once the fin',
    );
    expect(args?.querySelector(".step-tool-call-truncated")).toBeNull();
    expect(args?.textContent).not.toContain("Excerpt cut by the recording");
    // The result parsed, so it reads as its value — the failure of one payload
    // does not decide the other.
    const resultRows = [...(result?.querySelectorAll(".recorded-value-row") ?? [])].map(
      (node) => [
        node.querySelector(".recorded-value-key")?.textContent,
        node.querySelector(".recorded-value")?.textContent,
      ],
    );
    expect(resultRows).toEqual([["message_id", "msg_9c41f0"]]);
    expect(result?.querySelector(".step-tool-call-truncated")).toBeNull();
    // No size, in either direction: a byte figure over an excerpt describes
    // the excerpt rather than the payload it came from.
    expect(call.textContent).not.toContain("46");
    expect(call.textContent).not.toContain("characters");

    await act(async () => root.unmount());
  });

  it("gives a call that committed Messages the same parts as every other call", async () => {
    const withCommittedMessages: DashboardRunStepView = {
      ...step,
      tool_calls: [
        {
          invocation_key: "op-1",
          name: "im_session.send",
          status: "succeeded",
          args_excerpt: '{"channel": "me.dashboard"}',
          result_excerpt: '{"delivered": true}',
          source_line: 3,
          duration_ms: 1840,
          error_summary: null,
          outcome_certainty: "terminal_result",
          committed_message_ids: ["msg_9c41f0", "msg_9c41f1"],
        },
      ],
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RecordedStepFixture
          step={withCommittedMessages}
        />,
      );
    });
    const calls = container.querySelectorAll<HTMLElement>(".step-tool-card");
    expect(calls).toHaveLength(1);
    await act(async () => calls[0]!.querySelector<HTMLButtonElement>(".step-tool-card-main")?.click());

    // A call is its arguments, its result, its error and its late results. What
    // the Message ids of a sending syscall would add is a Message, and a Message
    // is read in the Mailbox rather than restated as identities here.
    const parts = [...calls[0]!.querySelectorAll(".step-tool-card-excerpts > span")].map((node) => node.textContent);
    expect(parts).toEqual(["args", "result"]);
    expect(calls[0]!.textContent).not.toContain("msg_9c41f0");
    expect(calls[0]!.textContent).not.toContain("msg_9c41f1");

    await act(async () => root.unmount());
  });

  it("shows when the model's completion was cut short", async () => {
    queryState.detail = {
      decision_operation_id: "operation-7",
      status: "completed",
      agent_summary: "Partial answer.",
      canonical_code: null,
      terminal_error: null,
      finish_reason: "length",
    };
    const { container, root } = await renderInspector(step, "output");

    expect(container.querySelector(".step-finish-reason")?.textContent).toContain("length");

    await act(async () => root.unmount());
  });

  it("renders every recorded Message and marks none of them with a wake tier", async () => {
    const withMixedWake: DashboardRunStepView = {
      ...step,
      wake_trigger: {
        categories: ["im", "system"],
        inputs: [
          {
            message_id: "wake-user",
            category: "im",
            sender: "user",
            preview: "Can you also fix the dark-frame path?",
          },
          {
            message_id: "wake-tool-result",
            category: "system",
            sender: "system",
            preview: "A Plugin tool task's result arrived; continue the Task.",
          },
        ],
      },
    };
    const mailboxItem = (index: number, messageId: string) => ({
      index,
      message: {
        meta: {
          message_id: messageId,
          name: "communication.message_posted",
          source: { kind: "runtime" as const, component_id: "test:history", content_authority: "runtime" as const },
          authority: "runtime" as const,
          at: "2026-02-02T10:40:00+08:00",
          reply_to: null,
          caused_by: null,
        },
        data: { text: messageId },
        guide: [],
        memory: [],
      },
      display_at: "2026-02-02T10:40:00+08:00",
    });
    queryState.context = {
      ...exactContext,
      mailbox_items: [
        mailboxItem(0, "wake-user"),
        mailboxItem(1, "wake-tool-result"),
        mailboxItem(2, "read-only"),
      ],
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RecordedStepFixture
          step={withMixedWake}
        />,
      );
    });

    const items = [...container.querySelectorAll(".step-message")];
    expect(items).toHaveLength(3);
    // Step Detail draws no per-Message Wake badge and no separate Wake line;
    // the ordered wake batch is a Task Overview timeline summary and is not
    // presented a second time here. So the three tiers decide nothing on this
    // surface: whichever tier admitted a Message, the Message renders and
    // carries no mark. This case previously claimed the opposite in its name
    // and comment while asserting exactly this — the assertion was right and
    // the narrative around it described a badge Step Detail had already lost.
    // The absence is the contract, which is why it is read rather than assumed.
    const marks = items.map((item) => {
      const mark = item.querySelector(".step-message-flag");
      if (mark === null) {
        return null;
      }
      return mark.classList.contains("is-quiet") ? "quiet" : "marked";
    });
    expect(marks).toEqual([null, null, null]);
    expect(container.querySelector(".step-mailbox")?.textContent).toContain("read-only");

    await act(async () => root.unmount());
  });

  it("shows no cut-short indicator for a normal completion", async () => {
    queryState.detail = {
      decision_operation_id: "operation-7",
      status: "completed",
      agent_summary: "Done.",
      canonical_code: null,
      terminal_error: null,
      finish_reason: "stop",
    };
    const { container, root } = await renderInspector();

    expect(container.querySelector(".step-finish-reason")).toBeNull();

    await act(async () => root.unmount());
  });

  it.each(["tool_use", "tool_calls", "end_turn"])("shows no cut-short indicator for the normal stop reason %s", async (finishReason) => {
    queryState.detail = {
      decision_operation_id: "operation-7",
      status: "completed",
      agent_summary: "Done.",
      canonical_code: null,
      terminal_error: null,
      finish_reason: finishReason,
    };
    const { container, root } = await renderInspector();

    expect(container.querySelector(".step-finish-reason")).toBeNull();

    await act(async () => root.unmount());
  });

  it("shows the cut-short indicator for a provider-native length stop", async () => {
    queryState.detail = {
      decision_operation_id: "operation-7",
      status: "completed",
      agent_summary: "Partial answer.",
      canonical_code: null,
      terminal_error: null,
      finish_reason: "max_tokens",
    };
    const { container, root } = await renderInspector(step, "output");

    expect(container.querySelector(".step-finish-reason")).not.toBeNull();

    await act(async () => root.unmount());
  });

  /**
   * The pane against the surface it was drawn from,
   * `plans/demos/task-page-convergence-demo.html`.
   *
   * The cases above each read one block. This one reads the page: which blocks
   * it is made of, in which order, and which landmark inside each makes that
   * block that block. Drift is a block moving, disappearing, appearing, or
   * losing the one fact it exists to state — none of which any single-block
   * case can see, and all of which is what the previous convergence lost.
   *
   * DOM rather than geometry: every statement here is about reading order and
   * presence, which the document already carries. Nothing below depends on a
   * class name that is only a style hook — each selector addresses a block or a
   * fact the demo also draws.
   */
  describe("recorded file touches", () => {


  it("keeps the syscall-only limitation reachable, not standing text, for an empty recorded touch list", async () => {
      queryState.evidence = { ...queryState.evidence!, ...{
          touched_files: [],
          touched_file_count: 0,
          touched_files_truncated: false,
          observed_at: 1770000002,
        } };
      queryState.detail = {
        ...queryState.detail!,

      };
      const { container, root } = await renderInspector();
      const block = container.querySelector(".step-recorded-file-touches");
      const help = block?.querySelector(".step-recorded-file-touches-help");
      expect(help?.getAttribute("data-tooltip")).toContain(
        "shell commands are not included",
      );
      expect(block?.textContent).not.toContain("shell commands are not included");
      expect(block?.textContent).toContain("No file touch was recorded for this Step.");
      await act(async () => root.unmount());
    });

    it("states when the recorded touch list is bounded", async () => {
      queryState.evidence = { ...queryState.evidence!, ...{
          touched_files: [
            {
              path: "/task/task-1/first.txt",
              directions: ["read"],
              touch_count: 1,
              operation_ids: ["operation-first"],
              location: { root: "workspace", source_context_id: "context-1", relative_path: "config.py" },
            },
          ],
          touched_file_count: 21,
          touched_files_truncated: true,
          observed_at: 1770000002,
        } };
      queryState.detail = {
        ...queryState.detail!,

      };
      const { container, root } = await renderInspector();
      expect(container.querySelector(".step-recorded-file-touches")?.textContent).toContain(
        "Showing 1 of 21 recorded paths.",
      );
      await act(async () => root.unmount());
    });
  });

  // The code, the ran/unrun boundary, and the compacted-prefix statement hang
  // on the Step, read from this Step's own recorded context rather than the
  // newest Step's.
  describe("code history, moved from the right column", () => {
  it("states this Step's own compacted prefix and the callable that retrieves it", async () => {
      queryState.context = {
        ...exactContext,
        code_history_compacted_until_step_seq: 6,
      };
      const { container, root } = await renderInspector();

      const compacted = container.querySelector(".step-code-history-compacted");
      expect(compacted).not.toBeNull();
      // A Step is shown counted from one: step_seq 0 to 6 read as Steps 1 to 7.
      expect(compacted?.textContent).toContain("1");
      expect(compacted?.textContent).toContain("7");
      expect(compacted?.textContent).toContain("task.search");

      await act(async () => root.unmount());
    });

    it("states no compacted prefix when this Step's own context carries none", async () => {
      const { container, root } = await renderInspector();

      expect(container.querySelector(".step-code-history-compacted")).toBeNull();

      await act(async () => root.unmount());
    });

    // Two Steps, each rendered from its own recorded context: the second
    // never shows the first's compacted-prefix statement.
    it("states a second Step's own context rather than the first Step's", async () => {
      queryState.context = { ...exactContext, code_history_compacted_until_step_seq: 2 };
      const first = await renderInspector();
      expect(first.container.querySelector(".step-code-history-compacted")?.textContent).toContain(
        "3",
      );
      await act(async () => first.root.unmount());

      queryState.context = { ...exactContext, code_history_compacted_until_step_seq: null };
      const second = await renderInspector();
      expect(second.container.querySelector(".step-code-history-compacted")).toBeNull();
      await act(async () => second.root.unmount());
    });
  });

  it.each([Locale.EN, Locale.ZH_CN])("states a Step's thinking, execution, total and tool-call times in the shared span format of %s", async (locale) => {
    setLocale(locale);
    const call = (key: string, duration_ms: number) => ({ invocation_key: key, name: "shell.run", status: "succeeded", args_excerpt: "{}", result_excerpt: "null", source_line: 1, duration_ms, error_summary: null, outcome_certainty: "terminal_result" as const });
    for (const [inference_ms, exec_ms, seconds] of [[300, 100, 0.4], [400_000, 52_000, 452]] as const) {
      const { container, root } = await renderInspector({ ...step, inference_ms, exec_ms, tool_calls: [call("op-1", seconds * 1000)] });
      await vi.waitFor(() => expect(container.querySelector(".step-tool-call-duration")).not.toBeNull(), untilObserved);
      const total = [...container.querySelectorAll(".step-run-meta-grid > div")].find((row) => row.querySelector("dt")?.textContent === t("workbench.stepDialog.metaDuration"));
      expectSharedSpan(total?.querySelector("dd")?.textContent ?? "", seconds);
      expectSharedSpan(container.querySelector(".step-tool-call-duration")?.textContent ?? "", seconds);
      expect(container.textContent).toContain(t("workbench.stepDialog.thinking", { duration: formatSpan(inference_ms / 1000) }));
      expect(container.textContent).toContain(t("workbench.stepDialog.execution", { duration: formatSpan(exec_ms / 1000) }));
      await act(async () => root.unmount());
    }
  });
});
