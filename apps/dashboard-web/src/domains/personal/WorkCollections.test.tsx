// @vitest-environment jsdom
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { untilObserved } from "@/__tests__/observedUpdate";
import { recordedCodeRun } from "@/__tests__/codeRunRecords";
import { expectSharedSpan } from "@/__tests__/sharedDuration";
import { formatSpan } from "@/primitives/span";
import { t } from "@/infra/i18n/t";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import type { DashboardInferenceDetailViewOutput } from "@/generated/ui/schemas";
import { createApiClient } from "@/infra/platform/apiClient";
import type { DashboardContextResultViewOutput } from "@/generated/ui/schemas";
import { submissionBodyText, WorkExecution, WorkSubmission, WorkSubmissionActions, WorkSubmissionHead } from "./WorkCollections";

vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: createApiClient("https://files.example") }) }));

/** A transport serving each result body's text and every other resource as a PDF. */
function resourceFetch(bodies: Readonly<Record<string, string>>) {
  return vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const resourceId = String(input instanceof Request ? input.url : input).split("/resources/")[1] ?? "";
    const body = bodies[resourceId];
    return body === undefined ? new Response("PDF", { headers: { "Content-Type": "application/pdf" } }) : new Response(body, { headers: { "Content-Type": "text/markdown" } });
  });
}

function runDetail(phase: DashboardInferenceDetailViewOutput["inference"]["phase"]): DashboardInferenceDetailViewOutput {
  return {
    context_id: "context",
    inference_id: "run",
    cursor: "cursor",
    observed_at: 1,
    turn_count: 2,
    code_run_count: 2,
    failed_code_run_count: 0,
    active_code_run_count: 0,
    inference: { context_id: "context", inference_id: "run", name: "Execution", phase, admitted_at: 1 },
    configuration: { lineage: [], settings: {}, setting_origins: [], plugins: [], secrets: [], permission_scopes: [] },
  };
}

describe("native results and execution evidence", () => {
  it("opens the exact committed submission and its canonical resource", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const fetch = resourceFetch({ notes: "Published report" });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    vi.stubGlobal("URL", URL);
    URL.createObjectURL = vi.fn(() => "blob:report");
    URL.revokeObjectURL = vi.fn();
    const submission = { context_id: "context", result_id: "message", inference_id: "run", source_context_id: null, source_inference_id: null, title: "Report", resources: [{ resource_id: "notes", name: "notes.md", media_type: "text/markdown" }, { resource_id: "resource", name: "report.pdf" }], primary_resource_id: "notes", work_item_id: "work", version: 1, committed_at: 1, unseen: false };
    await act(async () => root.render(<WorkSubmission submission={submission} text="Published report" connectionId="native" onWorkItem={vi.fn()} workItemLabel={() => "Review the work"} onOpenFile={vi.fn()} onOpenWorkspace={vi.fn()} />));
    const resourceTrigger = [...container.querySelectorAll("button")].find((button) => button.textContent === "report.pdf");
    await act(async () => resourceTrigger?.click());
    expect(fetch.mock.calls.at(-1)?.[0]).toBe("https://files.example/ui-api/v1/contexts/context/resources/resource");
    await act(async () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(document.activeElement).toBe(resourceTrigger);
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    expect(container.querySelector(".markdown-block")?.textContent).toBe("Published report");
    await act(async () => root.unmount());
    container.remove();
  });

  it("heads a Run with its recorded reason, lists its CodeRuns and shows no configuration or None return", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const onOpenCodeRun = vi.fn();
    const codeRuns = [recordedCodeRun({ code_run_id: "first", number: 0, title: "Listed the pages." }), recordedCodeRun({ code_run_id: "second", number: 1, status: "failed" })];
    const succeeded = { ...runDetail("succeeded"), inference: { ...runDetail("succeeded").inference, started_at: 10, settled_at: 70 } };
    await act(async () => root.render(<WorkExecution receivedAt={Date.now()} detail={succeeded} codeRuns={codeRuns} namespace={null} onOpenCodeRun={onOpenCodeRun} />));
    expect(container.querySelector(".page-head-reason")?.textContent).toContain("2");
    expect(container.querySelector(".run-return")).toBeNull();
    expect(container.querySelector(".settings-json-block, .readonly-text-panel")).toBeNull();
    expect(container.querySelector(".page-head-meta")?.textContent).toContain("36.0k");
    const rows = [...container.querySelectorAll<HTMLButtonElement>("button")];
    expect(rows.map((row) => row.querySelector(".subject-row-copy > span")?.classList.contains("run-code-run-unsummarized"))).toEqual([false, true]);
    expect(rows[0]?.querySelector(".subject-row-copy > span")?.textContent).toBe("Listed the pages.");
    expect(rows[1]?.querySelectorAll(".records-code-run-failed")).toHaveLength(1);
    await act(async () => rows[1]?.click());
    expect(onOpenCodeRun).toHaveBeenCalledWith("second");
    const failed = { ...runDetail("failed"), inference: { ...runDetail("failed").inference, failure: "RunFailed: 2 broken links" } };
    await act(async () => root.render(<WorkExecution receivedAt={Date.now()} detail={failed} codeRuns={[]} namespace={null} onOpenCodeRun={onOpenCodeRun} />));
    expect(container.querySelector(".page-head-reason")?.textContent).toBe("RunFailed: 2 broken links");
    await act(async () => root.unmount());
  });

  it("shows automatic execution metadata and keeps historical evidence read-only", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const detail = { ...runDetail("paused"), naming_usage: { model_id: "namer", input_tokens: 11, output_tokens: 3, cached_input_tokens: 0, total_cost: 0 }, inference: { ...runDetail("paused").inference, trigger_excerpt: "Investigate the pending question" } };
    await act(async () => root.render(<WorkExecution receivedAt={Date.now()} detail={detail} namespace={null} codeRuns={[]} onOpenCodeRun={vi.fn()} />));
    expect(container.querySelector(".page-head-title")?.textContent).toContain("Execution");
    expect(container.textContent).toContain("Investigate the pending question");
    expect(container.textContent).toContain("namer");
    expect(container.querySelectorAll("button, input, textarea")).toHaveLength(0);
    await act(async () => root.unmount());
  });
});

it("ticks a running CodeRun every second from server time, corrects its snapshot and freezes on settlement", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  const container = document.createElement("div"); const root = createRoot(container);
  const detail = { ...runDetail("running"), observed_at: 110, inference: { ...runDetail("running").inference, started_at: 100 } };
  const codeRun = recordedCodeRun({ code_run_id: "active", submitted_at: 90, started_at: 100, settled_at: null, status: "running", inference_ms: null, execution_ms: null });
  const render = (observed_at: number, row = codeRun) => root.render(<WorkExecution receivedAt={Date.now()} detail={{ ...detail, observed_at }} codeRuns={[row]} namespace={null} onOpenCodeRun={vi.fn()} />);
  const duration = () => container.querySelector(".subject-row-meta")?.textContent;
  try {
    await act(async () => render(110));
    const initial = duration();
    await act(async () => vi.advanceTimersByTime(1000));
    expect(duration()).not.toBe(initial);
    const firstTick = duration();
    await act(async () => vi.advanceTimersByTime(1000));
    expect(duration()).not.toBe(firstTick);
    await act(async () => render(130));
    expect(container.querySelector(".subject-row-meta time")?.getAttribute("dateTime")).toBe("PT30S");
    await act(async () => render(131, { ...codeRun, status: "succeeded", settled_at: 131, inference_ms: 20000, execution_ms: 1000 }));
    const settled = duration();
    await act(async () => vi.advanceTimersByTime(5000));
    expect(duration()).toBe(settled);
    expect(duration()).toContain(formatSpan(21));
  } finally { await act(async () => root.unmount()); vi.useRealTimers(); }
});


it.each(["confirmation", "choose_one"])("localizes runtime execution metadata in its rendered heading: %s", async name => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  setLocale(Locale.ZH_CN);
  const container = document.createElement("div"), root = createRoot(container);
  try {
    const detail = runDetail("paused");
    await act(async () => root.render(<WorkExecution receivedAt={Date.now()} detail={{ ...detail, inference: { ...detail.inference, name } }} namespace={null} codeRuns={[]} onOpenCodeRun={vi.fn()} />));
    expect(container.querySelector(".page-head-title")?.textContent).toBe(t(name === "confirmation" ? "chat.interactionCards.confirmationRequestBadge" : "chat.interactionCards.chooseOneRequestBadge"));
  } finally { await act(async () => root.unmount()); setLocale(Locale.EN); }
});

describe("the result dialog", () => {
  const text = "# Report\n\nConclusion first.";
  const submission = { context_id: "context", result_id: "two", source_context_id: null, source_inference_id: null, title: "Report", resources: [{ resource_id: "body", name: "out/report.md", media_type: "text/markdown" }], primary_resource_id: "body", work_item_id: "work", version: 2, committed_at: 1, unseen: false };

  it("drops a leading heading only when it is the title", () => {
    expect(submissionBodyText("Report", "# Report\n\nBody")).toBe("Body");
    expect(submissionBodyText("Report", "# Report")).toBe("");
    expect(submissionBodyText("Report", "# Summary\n\nBody")).toBe("# Summary\n\nBody");
    expect(submissionBodyText("Report", "Report\n\nBody")).toBe("Report\n\nBody");
    expect(submissionBodyText("Report", "# Report card\n\nBody")).toBe("# Report card\n\nBody");
  });

  it("gives each file a row and opens a located resource in Files", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    const onOpenFile = vi.fn();
    const show = (value: DashboardContextResultViewOutput) => root.render(<WorkSubmission submission={value} text={text} connectionId="native" onWorkItem={vi.fn()} workItemLabel={() => "Review the work"} onOpenFile={onOpenFile} onOpenWorkspace={vi.fn()} />);
    await act(async () => show(submission));
    expect(container.querySelectorAll(".result-dialog-rows > div")).toHaveLength(2);
    const location = { root: "workspace" as const, relative_path: "out/report.md", source_context_id: "context" };
    await act(async () => show({ ...submission, resources: [{ resource_id: "located", name: "report.md", location }, { resource_id: "loose", name: "loose.md", location: null }] }));
    const rows = [...container.querySelectorAll(".result-dialog-rows > div")];
    expect(rows).toHaveLength(3);
    expect(rows[0]?.textContent).toContain(`${t("personal.fileRoots.workspace")}/out/report.md`);
    await act(async () => rows[0]?.querySelector<HTMLButtonElement>("dd:last-child button")?.click());
    expect(onOpenFile).toHaveBeenCalledWith(location);
    expect(rows[1]?.textContent).toContain("loose.md");
    expect(rows[1]?.querySelectorAll("button")).toHaveLength(1);
    expect(container.querySelector(".markdown-block")?.querySelector("h1")).toBeNull();
    await act(async () => root.unmount()); container.remove();
  });

  it("downloads the primary file under its own name and shows the version choice only when there is one", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    const created: Blob[] = [];
    URL.createObjectURL = vi.fn((blob: Blob) => { created.push(blob); return "blob:result"; });
    URL.revokeObjectURL = vi.fn();
    const saved: string[] = [];
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function record(this: HTMLAnchorElement) { saved.push(this.download); });
    await act(async () => root.render(<><WorkSubmissionHead submission={{ ...submission, title: "Q3: report/final" }} sourceLabel="Personal Agent" /><WorkSubmissionActions submission={{ ...submission, title: "Q3: report/final" }} versions={[]} onVersion={vi.fn()} text={text} /></>));
    expect(container.querySelector("h2")?.textContent).toBe("Q3: report/final");
    expect(container.querySelector(".result-dialog-meta")?.textContent).toContain("Personal Agent");
    expect(container.querySelector('[aria-haspopup="listbox"]')).toBeNull();
    const buttons = [...container.querySelectorAll<HTMLButtonElement>(".result-dialog-actions button")];
    expect(container.querySelector(".result-dialog-meta button")).toBeNull();
    await act(async () => buttons[1]?.click());
    expect(saved).toEqual(["report.md"]);
    expect(await created[0]?.text()).toBe(text);
    await act(async () => root.render(<WorkSubmissionActions submission={submission} versions={[submission, { ...submission, result_id: "one", version: 1 }]} onVersion={vi.fn()} text={text} />));
    expect(container.querySelector('[aria-haspopup="listbox"]')).not.toBeNull();
    click.mockRestore();
    await act(async () => root.unmount()); container.remove();
  });
});

it.each([Locale.EN, Locale.ZH_CN])("states each settled CodeRun of an execution in the shared span format of %s", async (locale) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const initial = getLocale();
  setLocale(locale);
  const container = document.createElement("div"); const root = createRoot(container);
  const recorded = (id: string, number: number, inference_ms: number, execution_ms: number) => recordedCodeRun({ code_run_id: id, number, inference_ms, execution_ms });
  try {
    await act(async () => root.render(<WorkExecution receivedAt={Date.now()} detail={runDetail("succeeded")} codeRuns={[recorded("brief", 0, 300, 100), recorded("long", 1, 400_000, 52_000)]} namespace={null} onOpenCodeRun={vi.fn()} />));
    await vi.waitFor(() => expect(container.querySelectorAll(".subject-row-meta")).toHaveLength(2), untilObserved);
    const [brief, long] = [...container.querySelectorAll(".subject-row-meta")].map((node) => node.textContent ?? "");
    expectSharedSpan(brief ?? "", 0.4);
    expectSharedSpan(long ?? "", 452);
  } finally { await act(async () => root.unmount()); setLocale(initial); }
});
