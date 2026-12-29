// @vitest-environment jsdom
import { DashboardCodeRunDetailView } from "@/generated/ui/schemas";
import { act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { recordedCodeRunDetail, recordedOperation } from "@/__tests__/codeRunRecords";
import { expectSharedSpan } from "@/__tests__/sharedDuration";
import { DashboardCodeRunFilesView, DashboardCodeRunPromptView, type DashboardCodeRunDetailViewOutput, type DashboardCodeRunFilesViewOutput, type DashboardCodeRunPromptViewOutput } from "@/generated/ui/schemas";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { formatSpan } from "@/primitives/span";
import { CodeRunDetailBody, type CodeRunDetailPaneKey, type CodeRunRead } from "./CodeRunDetailBody";

const noFiles = DashboardCodeRunFilesView.parse({ context_id: "owner", code_run_id: "code-run", touched_files: [], touched_file_count: 0, touched_files_truncated: false, changes: [] });

type Given = {
  detail?: DashboardCodeRunDetailViewOutput;
  detailRead?: CodeRunRead<DashboardCodeRunDetailViewOutput>;
  files?: DashboardCodeRunFilesViewOutput;
  prompt?: CodeRunRead<DashboardCodeRunPromptViewOutput>;
  pane?: CodeRunDetailPaneKey;
};

describe("CodeRunDetailBody", () => {
  let host: HTMLElement;
  let root: Root;
  const openWorkItem = vi.fn();
  const openInference = vi.fn();
  const requestPrompt = vi.fn();

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    setLocale(Locale.EN);
    vi.clearAllMocks();
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
    setLocale(Locale.EN);
  });

  function Body({ detail = recordedCodeRunDetail(), detailRead, files = noFiles, prompt = { isLoading: false }, pane: first = "records" }: Given) {
    const [pane, setPane] = useState(first);
    const [requested, setRequested] = useState(false);
    return <CodeRunDetailBody
      connectionId="local"
      detailQuery={detailRead ?? { data: detail, isLoading: false }}
      filesQuery={{ data: files, isLoading: false }}
      inferenceName="Compare quotes"
      onOpenFile={vi.fn()}
      onOpenInference={openInference}
      onOpenWorkItem={openWorkItem}
      onPaneChange={setPane}
      onRequestPrompt={() => { requestPrompt(); setRequested(true); }}
      pane={pane}
      promptQuery={prompt}
      promptRequested={requested}
      workItemGoal={(id) => id === "work:a" ? "Compare the prices" : null}
    />;
  }

  async function render(given: Given = {}) {
    await act(async () => root.render(<Body {...given} />));
  }

  const button = (name: string) => [...host.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === name);
  const operation = (id: string) => host.querySelector<HTMLElement>(`[data-operation="${id}"]`);

  it("opens the Inference that submitted it", async () => {
    await render({ detail: recordedCodeRunDetail({ inference_id: "compare" }) });
    await act(async () => button(t("workbench.codeRun.inferenceLabel", { name: "Compare quotes" }))?.click());
    expect(openInference).toHaveBeenCalledWith("compare");
  });

  it("counts the tokens of a model request with and without cached input", async () => {
    const usage = { model_call_count: 1, model_id: "model", input_tokens: 10, cached_input_tokens: 0, cache_write_input_tokens: 0, output_tokens: 5 };
    await render({ detail: recordedCodeRunDetail({ usage }) });
    expect(host.textContent).toContain(t("workbench.codeRun.tokensInOut", { input: "10", output: "5" }));
    await render({ detail: recordedCodeRunDetail({ usage: { ...usage, cached_input_tokens: 4 } }) });
    expect(host.textContent).toContain(t("workbench.codeRun.tokensInOutCached", { input: "10", cached: "4", output: "5" }));
  });

  describe("output", () => {
    it("shows the value, the printed text and the error text apart", async () => {
      await render({ pane: "output", detail: recordedCodeRunDetail({}, { value: "{'total': 3}", stdout: { text: "three rows", omitted_characters: 0 }, stderr: { text: "a warning", omitted_characters: 12 } }) });
      for (const [label, text] of [["workbench.codeRun.value", "{'total': 3}"], ["workbench.codeRun.stdout", "three rows"], ["workbench.codeRun.stderr", "a warning"]] as const) {
        expect(host.querySelector(`section[aria-label="${t(label)}"]`)?.textContent).toContain(text);
      }
      expect(host.textContent).toContain(t("workbench.codeRun.charactersOmitted", { count: 12 }));
    });

    it("heads a failure with its reason and marks its line, dimming what never ran", async () => {
      await render({ pane: "output", detail: recordedCodeRunDetail({ status: "failed" }, { error: { summary: "KeyError: 'svc'", executed_line_count: 1 } }) });
      const alert = host.querySelector("[role='alert']");
      expect(alert?.textContent).toContain("KeyError: 'svc'");
      expect(alert?.textContent).toContain(t("personal.pageStatus.failedAtLine", { line: 2 }));
      expect(host.querySelector("[data-code-line='2']")?.classList).toContain("is-raised");
      expect(host.querySelector("[data-code-line='3']")?.classList).toContain("is-unrun");
    });

    it("marks no line for a failure that names none", async () => {
      await render({ pane: "output", detail: recordedCodeRunDetail({ status: "failed" }, { error: { summary: "Provider failed" } }) });
      expect(host.querySelector("[role='alert']")?.textContent).toContain("Provider failed");
      expect(host.querySelector(".is-raised")).toBeNull();
    });

    it("states where an error is located only when the CodeRun records it", async () => {
      const location = "LiveAgentStepExecution.run.sandbox";
      await render({ pane: "output", detail: recordedCodeRunDetail({ status: "interrupted" }, { error: { summary: "killed", location } }) });
      expect(host.querySelector("small")?.textContent).toBe(location);
      await render({ pane: "output", detail: recordedCodeRunDetail({ status: "interrupted" }, { error: { summary: "killed" } }) });
      expect(host.textContent).not.toContain(location);
    });

    it("says whether an interrupted CodeRun had begun", async () => {
      await render({ pane: "output", detail: recordedCodeRunDetail({ status: "interrupted", started_at: null }) });
      expect(host.textContent).toContain(t("workbench.codeRun.interruptedBeforeCode"));
      await render({ pane: "output", detail: recordedCodeRunDetail({ status: "interrupted" }) });
      expect(host.textContent).toContain(t("workbench.codeRun.interruptedWhileRunning"));
    });

    it("states the recorded cause of an interruption", async () => {
      const cause = "The Runtime could not record this CodeRun's settlement";
      await render({ pane: "output", detail: recordedCodeRunDetail({ status: "interrupted" }, { error: { summary: cause } }) });
      expect(host.textContent).toContain(t("workbench.codeRun.interruptedCause", { cause }));
    });

    it("says why a CodeRun asked the model to decide", async () => {
      await render({ pane: "output", detail: recordedCodeRunDetail({ status: "needs_decision" }, { decision_reason: "two totals disagree" }) });
      expect(host.textContent).toContain(t("workbench.codeRun.needsDecisionReason", { reason: "two totals disagree" }));
    });

    it("says where running code waits, and that nothing is printed yet", async () => {
      await render({ pane: "output", detail: recordedCodeRunDetail({ status: "running", settled_at: null }, { stdout: null, stopped_at: { line: 2, waiting_for: "shell.run" } }) });
      expect(host.textContent).toContain(t("workbench.codeRun.atLine", { line: 2 }));
      expect(host.textContent).toContain(t("workbench.codeRun.waitingFor", { subject: "shell.run" }));
      expect(host.textContent).toContain(t("workbench.codeRun.outputNotYet"));
    });

    it.each(["length", "max_tokens", "MAX_TOKENS"])("says the model's answer was cut short for %s", async (finish_reason) => {
      await render({ pane: "output", detail: recordedCodeRunDetail({}, { finish_reason }) });
      expect(host.textContent).toContain(t("workbench.codeRun.cutShort", { reason: finish_reason }));
    });

    it.each(["tool_use", "tool_calls", "end_turn", "stop"])("says nothing about the normal stop %s", async (finish_reason) => {
      await render({ pane: "output", detail: recordedCodeRunDetail({}, { finish_reason }) });
      expect(host.querySelector(".code-run-finish-reason")).toBeNull();
    });
  });

  describe("changes", () => {
    it("reports unavailable variables when the settlement kept only counts", async () => {
      const detail = recordedCodeRunDetail({ namespace_change_counts: { variables: 1, handles: 0, functions: 0 } });
      await render({ pane: "changes", detail });
      expect(host.textContent).toContain("The variables for this execution were not kept.");
      expect(host.textContent).not.toContain(t("workbench.codeRun.noChanges"));
    });

    it("distinguishes a missing Step observation from an empty change set", async () => {
      await render({ pane: "changes", detail: recordedCodeRunDetail({}, { namespace_changes: null }) });
      expect(host.textContent).toContain(t("workbench.namespace.notKept"));
      expect(host.textContent).not.toContain(t("workbench.codeRun.noChanges"));
    });

    it("shows the previous and current values, omitted names and expandable Handle details", async () => {
      const detail = DashboardCodeRunDetailView.parse({ ...recordedCodeRunDetail(), namespace_changes: {
        variables: [{ name: "price", type_label: "int", kind: "changed", previous: "42", current: "57" }],
        handles: [{ name: "report", type_label: "WorkItemHandle", kind: "added", previous: null, current: { identity: { work_item_id: "work:a" }, details: { phase: "active" } } }],
        omitted: 13,
      } });
      await render({ pane: "changes", detail });
      expect(host.textContent).toContain("price");
      expect(host.textContent).toContain("42");
      expect(host.textContent).toContain("57");
      expect(host.textContent).toContain("13");
      await act(async () => host.querySelector<HTMLElement>("summary")?.click());
      expect(host.textContent).toContain("work:a");
    });
    it("names a changed WorkItem by its goal and leads to it", async () => {
      await render({ pane: "changes", detail: recordedCodeRunDetail({ work_item_transitions: [{ work_item_id: "work:a", transition: "completed" }] }) });
      expect(host.textContent).toContain(t("personal.workTransition.completed"));
      await act(async () => button("Compare the prices")?.click());
      expect(openWorkItem).toHaveBeenCalledWith("work:a");
    });

    it("says when the CodeRun changed nothing, and when it may still", async () => {
      await render({ pane: "changes", detail: recordedCodeRunDetail({}, { namespace_changes: { variables: [], handles: [], omitted: 0 } }) });
      expect(host.textContent).toContain(t("workbench.codeRun.noChanges"));
      await render({ pane: "changes", detail: recordedCodeRunDetail({ status: "running", settled_at: null }) });
      expect(host.textContent).toContain(t("workbench.codeRun.changesNotYet"));
    });
  });

  describe("run details", () => {
    it("shows the tool result beside both underlying answers, without an empty arguments object", async () => {
      const detail = DashboardCodeRunDetailView.parse({ ...recordedCodeRunDetail(), code_run: {
        ...recordedCodeRunDetail().code_run, operations: [
          recordedOperation({
            operation_id: "sum", result_excerpt: "19", tool_call: true, effects: [
              recordedOperation({ operation_id: "one", parent_operation_id: "sum", result_excerpt: "7" }),
              recordedOperation({ operation_id: "two", parent_operation_id: "sum", result_excerpt: "12" }),
            ],
          }),
        ],
      } });
      await render({ detail });
      expect(operation("sum")?.textContent).toContain("19");
      expect(operation("sum")?.textContent).not.toContain("{}");
      expect(host.querySelectorAll(".code-run-operation-name")).toHaveLength(1);
      await act(async () => operation("sum")?.querySelector("button")?.click());
      expect(host.querySelectorAll(".code-run-operation-name")).toHaveLength(1);
      expect(operation("one")?.textContent).toContain("7");
      expect(operation("two")?.textContent).toContain("12");
    });
    it("opens an Operation on its payloads and locates its line, clearing it on a second press", async () => {
      await render({ detail: recordedCodeRunDetail({ operations: [
        recordedOperation({ operation_id: "a", name: "shell.run", args_excerpt: '{"command": "ls"}', source_line: 2 }),
        recordedOperation({ operation_id: "b", name: "files.write", outcome: "failed", error_summary: "disk full" }),
      ] }) });
      const main = operation("a")?.querySelector("button");
      await act(async () => main?.click());
      expect(main?.getAttribute("aria-expanded")).toBe("true");
      expect(host.querySelector("[data-code-line='2']")?.classList).toContain("is-highlighted");
      await act(async () => main?.click());
      expect(host.querySelector(".is-highlighted")).toBeNull();
      expect(operation("b")?.textContent).toContain(t("workbench.codeRun.operationOutcome.failed"));
      expect(operation("b")?.textContent).toContain("disk full");
      expect(operation("b")?.querySelector("button")?.hasAttribute("aria-pressed")).toBe(false);
    });

    it("sets an Operation raised inside another under it, and one whose parent is elsewhere at the top", async () => {
      await render({ detail: recordedCodeRunDetail({ operations: [
        recordedOperation({ operation_id: "outer" }),
        recordedOperation({ operation_id: "inner", parent_operation_id: "outer" }),
        recordedOperation({ operation_id: "adopted", parent_operation_id: "another-code-run" }),
      ] }) });
      const nested = host.querySelector(".is-nested");
      expect(nested?.contains(operation("inner"))).toBe(true);
      expect(nested?.contains(operation("adopted"))).toBe(false);
    });

    it("says that an Operation without a known result may have run", async () => {
      await render({ detail: recordedCodeRunDetail({ operations: [recordedOperation({ operation_id: "a", outcome: "outcome_unknown", certainty: "may_have_run" })] }) });
      expect(operation("a")?.textContent).toContain(t("workbench.codeRun.operationOutcome.outcome_unknown"));
      expect(operation("a")?.textContent).toContain(t("workbench.codeRun.operationMayHaveRun"));
    });

    it("says of work that goes on under its Handle that it runs", async () => {
      await render({ detail: recordedCodeRunDetail({ operations: [recordedOperation({ operation_id: "a", outcome: null, certainty: "running" })] }) });
      expect(operation("a")?.textContent).toContain(t("workbench.codeRun.operationRunning"));
      expect(operation("a")?.textContent).not.toContain(t("workbench.codeRun.operationPending"));
      expect(operation("a")?.textContent).not.toContain(t("workbench.codeRun.operationMayHaveRun"));
    });

    it("shows an excerpt the recording cut as it was recorded", async () => {
      const excerpt = '{"text": "abc…';
      await render({ detail: recordedCodeRunDetail({ operations: [recordedOperation({ operation_id: "a", args_excerpt: excerpt })] }) });
      await act(async () => operation("a")?.querySelector("button")?.click());
      expect(operation("a")?.textContent).toContain(excerpt);
    });

    it.each([Locale.EN, Locale.ZH_CN])("states every duration in the shared span format of %s", async (locale) => {
      setLocale(locale);
      await render({ detail: recordedCodeRunDetail({ inference_ms: 72_000, execution_ms: 5_000, operations: [recordedOperation({ operation_id: "a", duration_ms: 4_000 })] }) });
      const text = host.textContent ?? "";
      expect(text).toContain(formatSpan(77));
      expect(text).toContain(t("workbench.codeRun.thinking", { duration: formatSpan(72) }));
      expect(text).toContain(t("workbench.codeRun.execution", { duration: formatSpan(5) }));
      expectSharedSpan(operation("a")?.querySelector(".code-run-operation-meta")?.textContent ?? "", 4);
    });

    it("omits the model and its tokens for code no model wrote", async () => {
      await render({ detail: recordedCodeRunDetail({ origin: "subscription", inference_id: null, subscription_id: "sub-1", usage: null }) });
      expect([...host.querySelectorAll("dt")].map((item) => item.textContent)).not.toContain(t("workbench.codeRun.tokens"));
      expect(button(t("workbench.codeRun.loadPrompt"))).toBeUndefined();
    });

    it("reads the prompt only when asked, and shows each message under its role", async () => {
      const prompt = DashboardCodeRunPromptView.parse({ context_id: "owner", code_run_id: "code-run", messages: [
        { role: "system", content: "You run code.", tool_calls: [], tool_call_id: null },
        { role: "user", content: "Compare 👍", tool_calls: [], tool_call_id: null },
        { role: "assistant", content: "", tool_calls: [{ call_id: "call-1", name: "code", code: "print(1)" }], tool_call_id: null },
      ] });
      await render({ prompt: { data: prompt, isLoading: false } });
      expect(host.textContent).not.toContain("You run code.");
      await act(async () => button(t("workbench.codeRun.loadPrompt"))?.click());
      expect(requestPrompt).toHaveBeenCalledTimes(1);
      const messages = [...host.querySelectorAll(".code-run-prompt-message")];
      expect(messages.map((item) => item.querySelector("code")?.textContent)).toEqual(["system", "user", "assistant"]);
      expect(messages[1]?.textContent).toContain(t("workbench.codeRun.characters", { count: 9 }));
      expect(messages[2]?.textContent).toContain("print(1)");
    });

    it("shows each archived input and its recorded guide separately from the prompt", async () => {
      const prompt = DashboardCodeRunPromptView.parse({
        context_id: "owner", code_run_id: "code-run",
        messages: [{ role: "user", content: "Recorded mailbox", tool_calls: [], tool_call_id: null }],
        inputs: [{
          meta: { message_id: "question", authority: "user", name: "communication.message_posted", at: "2026-12-21T10:00:00+08:00", source: { kind: "endpoint", endpoint_id: "me" } },
          data: { content: { kind: "text", text: "Add up the ledger." } },
          guide: ["Reply to this message."], memory: [], media: [],
        }],
      });
      await render({ prompt: { data: prompt, isLoading: false } });
      await act(async () => button(t("workbench.codeRun.loadPrompt"))?.click());
      await act(async () => host.querySelector<HTMLElement>("summary")?.click());
      expect(host.textContent).toContain("Add up the ledger.");
      expect(host.textContent).toContain("Reply to this message.");
      expect(host.textContent).toContain("communication.message_posted");
      expect(host.textContent).toContain("Recorded mailbox");
    });

    it("says when no prompt was recorded", async () => {
      await render({ prompt: { data: DashboardCodeRunPromptView.parse({ context_id: "owner", code_run_id: "code-run", messages: null }), isLoading: false } });
      await act(async () => button(t("workbench.codeRun.loadPrompt"))?.click());
      expect(host.textContent).toContain(t("workbench.codeRun.promptNotRecorded"));
    });
  });

  it("offers a retry for a read that failed", async () => {
    const refetch = vi.fn();
    await render({ detailRead: { isLoading: false, isError: true, error: new Error("offline"), refetch } });
    await act(async () => button(t("personal.retry"))?.click());
    expect(refetch).toHaveBeenCalledTimes(1);
  });
});
