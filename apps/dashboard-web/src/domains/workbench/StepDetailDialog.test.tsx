// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { notifyManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DashboardRunStepView } from "@/generated/ui/schemas";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { t } from "@/infra/i18n/t";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { formatSpan } from "@/primitives/span";
import { StepDetailDialog } from "./StepDetailDialog";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  const api = createApiClient("https://step.example");
  return { useConnectionApi: () => ({ api }) };
});

const streamed = vi.hoisted(() => vi.fn());
vi.mock("@/domains/personal/useRunExecutionStream", () => ({ useRunExecutionStream: streamed }));

const target = { connectionId: "local", contextId: "owner", runId: "run" };
const STEP_COUNT = 148;
const PAGE = 100;
const FAILED_AT = 92;
const WAITING_AT = 30;

function stepId(index: number) { return `step-${index}`; }

// The workspace's second Run begins here, so stepping and the list cross a Run boundary.
const SECOND_RUN_AT = 51;

function stepRecord(index: number, overrides: Partial<DashboardRunStepView> = {}): DashboardRunStepView {
  return {
    step_id: stepId(index), context_id: "owner", run_id: index < SECOND_RUN_AT ? "run" : "run-2", step_seq: index, status: index === FAILED_AT ? "failed" : "completed",
    agent_summary: index === 7 ? "Count errors per service" : null, error: null, input_tokens: 18000, output_tokens: 400, cached_input_tokens: 9000,
    inference_ms: 3100, exec_ms: 400, admitted_at: 1770000000 + index, settled_at: 1770000001 + index,
    work_item_transitions: index === WAITING_AT ? [{ work_item_id: "work:a", transition: "wait_registered" }] as DashboardRunStepView["work_item_transitions"] : [],
    tool_calls: [], wake_trigger: { categories: [], inputs: [], entry_state: "continuation" },
    ...overrides,
  };
}

type Fixture = { detail?: object; context?: object; step?: Partial<DashboardRunStepView>; phase?: string };
let requests: string[] = [];

function serve(fixture: Fixture = {}) {
  requests = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(async (input) => {
    const url = new URL(input instanceof Request ? input.url : String(input));
    const path = url.pathname;
    requests.push(`${path}${url.search}`);
    const stepMatch = /\/steps\/(step-\d+)(\/[a-z/-]+)?$/.exec(path);
    if (stepMatch !== null) {
      const index = Number(stepMatch[1]?.slice(5));
      if (stepMatch[2] === "/detail") return Response.json({ status: index === FAILED_AT ? "failed" : "completed", mode: "normal", agent_summary: null, canonical_code: "a = 1\nb = 2\nc = 3\n", text_output: { text: "printed", total_characters: 7, omitted_characters: 0 }, terminal_error: null, ...fixture.detail });
      if (stepMatch[2] === "/full-context") return Response.json({ context_id: "owner", run_id: "run", step_id: stepId(index), step_seq: index, availability: "available", unavailable_reason: null, operation_id: "op", operation_phase: null, operation_outcome: null, model_id: "primary", parser_version: "2", data_plane_sections: [], memory_root: null, full_context: [], mailbox_items: [], ...fixture.context });
      if (stepMatch[2] !== undefined) return Response.json({ context_id: "owner", run_id: "run", step_id: stepId(index), cursor: "c", observed_at: 1, touched_files: [], touched_file_count: 0, touched_files_truncated: false });
      return Response.json(stepRecord(index, fixture.step));
    }
    if (path.endsWith("/contexts/owner/steps")) {
      const after = url.searchParams.get("after_seq");
      const limit = Number(url.searchParams.get("limit"));
      const start = after === null ? 0 : Number(after) + 1;
      const end = Math.min(start + limit, STEP_COUNT);
      return Response.json({ context_id: "owner", items: Array.from({ length: end - start }, (_, offset) => stepRecord(start + offset)), total: STEP_COUNT, next_after_seq: end < STEP_COUNT ? end - 1 : null });
    }
    if (path.endsWith("/steps")) {
      const after = url.searchParams.get("after");
      const start = after === null ? 0 : Number(after.slice(5)) + 1;
      const end = Math.min(start + PAGE, STEP_COUNT);
      return Response.json({ context_id: "owner", run_id: "run", items: Array.from({ length: end - start }, (_, offset) => stepRecord(start + offset)), next_after: end < STEP_COUNT ? stepId(end - 1) : null });
    }
    if (path.endsWith("/runs/run")) {
      return Response.json({ context_id: "owner", run_id: "run", cursor: "c", observed_at: 1, run: { context_id: "owner", run_id: "run", phase: fixture.phase ?? "succeeded", name: "Run", admitted_at: 1 }, step_count: STEP_COUNT, steps: [{ context_id: "owner", run_id: "run", step_id: stepId(STEP_COUNT - 1) }], observed_namespace_step: null, configuration: { lineage: [], settings: {}, setting_origins: [], plugins: [], secrets: [], permission_scopes: [] } });
    }
    return Response.json({ code: "unavailable", message: path, detail: {}, request_id: "r" }, { status: 503 });
  }));
}

describe("StepDetailDialog", () => {
  let root: Root;
  let host: HTMLElement;
  const select = vi.fn();
  const close = vi.fn();
  const navigate = vi.fn();

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    setLocale(Locale.EN);
    select.mockClear(); close.mockClear(); navigate.mockClear();
    host = document.createElement("div");
    const layer = document.createElement("div");
    layer.id = "dialog-layer-root";
    document.body.append(host, layer);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    document.body.innerHTML = "";
    vi.restoreAllMocks();
  });

  let client: QueryClient;

  function wrap(children: ReactNode) {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  }

  async function open(index: number, fixture: Fixture = {}) {
    serve(fixture);
    await act(async () => root.render(wrap(<StepDetailDialog target={target} stepId={stepId(index)} onNavigate={navigate} onClose={close} onSelectStep={select} />)));
    await loaded(index);
    return document.querySelector<HTMLElement>("[role='dialog']")!;
  }

  // Waits on what a case reads rather than on time, which host load stretches.
  async function observe(check: () => void) {
    await act(async () => { await vi.waitFor(check, untilObserved); });
  }

  // The client tells React of a read one notification turn after its cache holds
  // it. Notifications run first in, first out, so one queued now runs after them.
  async function delivered() {
    await act(async () => { await new Promise<void>((resolve) => { notifyManager.schedule(resolve); }); });
  }

  // Leaving each act scope runs the effects its renders caused, so a read they
  // start is in flight before the client is next asked whether it is idle.
  async function quiet(landed: () => void) {
    await observe(landed);
    do {
      await observe(() => expect(client.isFetching()).toBe(0));
      await delivered();
    } while (client.isFetching() > 0);
  }

  const position = (index: number) => t("workbench.stepDialog.position", { current: index + 1, total: STEP_COUNT });

  // The Step's place in the workspace is its last chained read; the rest start on mounting.
  async function loaded(index: number) {
    await quiet(() => expect(button(position(index))).toBeDefined());
  }

  const tab = (name: string) => [...document.querySelectorAll<HTMLButtonElement>("[role='tab']")].find((item) => item.textContent?.startsWith(name));

  async function openPane(index: number, pane: string, fixture: Fixture = {}) {
    const dialog = await open(index, fixture);
    await act(async () => tab(pane)?.click());
    return dialog;
  }

  const button = (name: string) => [...document.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.getAttribute("aria-label") === name || item.textContent === name);

  it.each([Locale.EN, Locale.ZH_CN])("names the namespace tab for the variables it lists in %s", async (locale) => {
    setLocale(locale);
    await open(7);
    const tabs = [...document.querySelectorAll<HTMLButtonElement>("[role='tab']")].map((item) => item.textContent ?? "");
    expect(tabs.some((label) => label.startsWith(t("workbench.stepDialog.variablesHeading")))).toBe(true);
    setLocale(Locale.EN);
  });

  it("titles the Step with its summary, and with its ordinal when it has none", async () => {
    const summarised = await open(7);
    expect(summarised.querySelector("h2")?.textContent).toBe("Count errors per service");
    expect(summarised.getAttribute("aria-label")).toBe("Count errors per service");
    await act(async () => root.unmount());
    root = createRoot(host);
    const plain = await open(11);
    expect(plain.querySelector("h2")?.textContent).toBe(t("personal.stepNumber", { number: 12 }));
  });

  it("puts code beside the tabs, and opens Run details on how the Step ran", async () => {
    const dialog = await open(7);
    expect(dialog.querySelectorAll(".step-detail-code .code-block--numbered [data-code-line]")).toHaveLength(3);
    expect([...dialog.querySelectorAll("[role='tab']")].map((item) => item.getAttribute("data-step-tab"))).toEqual(["output", "changes", "records"]);
    expect(dialog.querySelector(".step-detail-output-text")?.textContent).toBe("printed");
    expect(dialog.querySelector(".step-detail-foot")).toBeNull();
    await act(async () => tab(t("workbench.stepDialog.runDetails"))?.click());
    const cells = Object.fromEntries([...dialog.querySelectorAll(".step-run-meta-grid > div")].map((cell) => [cell.querySelector("dt")?.textContent, cell.querySelector("dd")?.textContent]));
    expect(Object.keys(cells)).toEqual([t("workbench.stepDialog.metaStart"), t("workbench.stepDialog.metaDuration"), t("workbench.stepDialog.metaModel"), t("workbench.stepDialog.metaTokens")]);
    expect(cells[t("workbench.stepDialog.metaDuration")]).toBe(formatSpan(3.5));
    expect(cells[t("workbench.stepDialog.metaModel")]).toBe("primary");
    expect(cells[t("workbench.stepDialog.metaTokens")]).toBe(t("workbench.stepDialog.tokensInOutCached", { input: "18.0k", cached: "9.0k", output: "400" }));
    const facts = dialog.querySelector(".step-run-meta-facts")?.textContent ?? "";
    for (const part of [t("workbench.stepDialog.runLabel", { name: "Run" }), t("workbench.stepDialog.wakeTemplate", { reason: t("workbench.stepDialog.wakePreviousStep") }), t("workbench.stepDialog.thinking", { duration: formatSpan(3.1) }), t("workbench.stepDialog.execution", { duration: formatSpan(0.4) })]) {
      expect(facts).toContain(part);
    }
  });

  it("steps by button and arrow key across Runs from one short read, without paging the workspace", async () => {
    await open(50);
    expect(button(position(50))).toBeDefined();
    await act(async () => button(t("workbench.stepDialog.next"))?.click());
    expect(select).toHaveBeenLastCalledWith(stepId(51), "run-2");
    await act(async () => { document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true })); });
    expect(select).toHaveBeenLastCalledWith(stepId(49), "run");
    const pages = requests.filter((request) => /\/steps(\?|$)/.test(request));
    expect(pages.every((request) => new URL(request, "https://step.example").searchParams.get("limit") === "3")).toBe(true);
  });

  it("goes nowhere past either end of the workspace", async () => {
    await open(0);
    expect(button(t("workbench.stepDialog.previous"))?.getAttribute("aria-disabled")).toBe("true");
    await act(async () => button(t("workbench.stepDialog.previous"))?.click());
    await act(async () => { document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true })); });
    expect(select).not.toHaveBeenCalled();
  });

  it("leaves arrow keys to a text field and to a dialog stacked above it", async () => {
    await open(50);
    const other = document.createElement("section");
    other.setAttribute("role", "dialog");
    const inner = document.createElement("button");
    other.append(inner);
    document.body.append(other);
    await act(async () => { inner.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })); });
    expect(select).not.toHaveBeenCalled();
  });

  it("closes on Escape, and Escape in the step list closes only the list", async () => {
    await open(50);
    await act(async () => button(position(50))?.click());
    await observe(() => expect(document.querySelector(".step-picker input")).not.toBeNull());
    const search = document.querySelector<HTMLInputElement>(".step-picker input")!;
    await act(async () => { search.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true })); });
    expect(document.querySelector(".step-picker")).toBeNull();
    expect(close).not.toHaveBeenCalled();
    await act(async () => { document.body.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true })); });
    expect(close).toHaveBeenCalledTimes(1);
  });

  describe("the step list of a long workspace", () => {
    async function openList(index: number) {
      await open(index);
      await act(async () => button(position(index))?.click());
      await quiet(() => expect(document.querySelector(`[data-step-row='${stepId(index)}']`)).not.toBeNull());
    }
    const detailReads = () => requests.filter((request) => /\/steps\/step-\d+\/(detail|full-context)/.test(request));
    const visibleNumbers = () => [...document.querySelectorAll(".step-picker-number")].map((item) => Number(item.textContent));

    it("loads pages up to the current Step and reads no other Step's detail", async () => {
      vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) { return { top: this.tagName === "LI" ? 4000 : 0, height: 0 } as DOMRect; });
      await openList(120);
      expect(document.querySelectorAll(".step-picker-row")).toHaveLength(STEP_COUNT);
      expect(document.querySelector("[aria-current='step']")?.getAttribute("data-step-row")).toBe(stepId(120));
      expect(document.querySelector<HTMLElement>(".step-picker-list")?.scrollTop).toBe(4000);
      expect(new Set(detailReads().map((request) => /step-\d+/.exec(request)?.[0]))).toEqual(new Set([stepId(120)]));
    });

    it("stays on the first page while the current Step is on it", async () => {
      await openList(10);
      expect(document.querySelectorAll(".step-picker-row")).toHaveLength(PAGE);
    });

    it("answers a filter for the whole workspace by loading the rest", async () => {
      await openList(10);
      await act(async () => button(t("workbench.stepDialog.filterFailed"))?.click());
      await observe(() => expect(visibleNumbers()).toEqual([FAILED_AT + 1]));
      await act(async () => button(t("workbench.stepDialog.filterWaiting"))?.click());
      await observe(() => expect(visibleNumbers()).toEqual([WAITING_AT + 1]));
    });

    it("finds a Step by number and by text, and opens the one picked", async () => {
      await openList(10);
      const search = document.querySelector<HTMLInputElement>(".step-picker input")!;
      const type = async (value: string) => {
        await act(async () => {
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(search, value);
          search.dispatchEvent(new Event("input", { bubbles: true }));
        });
      };
      await type("147");
      await observe(() => expect(visibleNumbers()).toEqual([147]));
      await type("count errors");
      await observe(() => expect(visibleNumbers()).toEqual([8]));
      await act(async () => document.querySelector<HTMLButtonElement>(".step-picker-row")?.click());
      expect(select).toHaveBeenLastCalledWith(stepId(7), "run");
      expect(document.querySelector(".step-picker")).toBeNull();
    });

    it("says when nothing matches", async () => {
      await openList(10);
      const search = document.querySelector<HTMLInputElement>(".step-picker input")!;
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(search, "zzz");
        search.dispatchEvent(new Event("input", { bubbles: true }));
      });
      await observe(() => expect(document.querySelector(".step-picker-empty")).not.toBeNull());
    });
  });

  describe("changes", () => {
    const variable = (name: string, kind: string, type_label = "int", previous_excerpt: string | null = null, current_excerpt: string | null = "1") => ({ public_path: name, kind, type_label, previous_excerpt, current_excerpt });

    it("marks each kind, strikes a previous value, and sorts noise last behind the rest", async () => {
      const dialog = await openPane(7, t("workbench.stepDialog.variablesHeading"), { context: { variables_diff: { items: [
        variable("re", "added", "module"),
        variable("analysis", "changed", "dict", "{'a': 1}", "{'a': 2}"),
        variable("gone", "removed", "int", "9", null),
        variable("b", "added"), variable("c", "added"), variable("d", "added"), variable("e", "added"),
      ] } } });
      const names = () => [...dialog.querySelectorAll(".step-change-name:not(details:not([open]) .step-change-name)")].map((item) => item.textContent);
      const marks = [...dialog.querySelectorAll(".step-change-mark")].map((item) => item.textContent);
      expect(names()).toEqual(["analysis", "gone", "b", "c", "d"]);
      expect(marks.slice(0, 3)).toEqual(["~", "−", "+"]);
      expect(dialog.querySelector(".step-change.is-changed s")?.textContent).toBe("{'a': 1}");
      expect(dialog.querySelector(".step-change.is-changed .step-change-value > span")?.textContent).toBe("{'a': 2}");
      await act(async () => dialog.querySelector<HTMLElement>(".step-change ~ details > summary")?.click());
      expect(names()).toEqual(["analysis", "gone", "b", "c", "d", "e", "re"]);
    });

    it("expands a row in place, showing a Handle's compared fields", async () => {
      const handle = { public_path: "browser", handle_type: "Browser", lifecycle_kind: "resource", state: { identity: {}, kind: "browser", reference: "present", summary: "open at example.com" } };
      const dialog = await openPane(7, t("workbench.stepDialog.variablesHeading"), { context: { handles_diff: { items: [{ public_path: "browser", kind: "added", current: handle }], omitted_count: 0 } } });
      const row = dialog.querySelector<HTMLButtonElement>(".step-change-row");
      expect(row?.getAttribute("aria-expanded")).toBe("false");
      expect(dialog.querySelector(".step-change-value")?.textContent).toBe("open at example.com");
      await act(async () => row?.click());
      expect(row?.getAttribute("aria-expanded")).toBe("true");
      expect(dialog.querySelector(".step-change-detail")?.textContent).toContain("Browser");
    });

    describe("a Handle holding a Work Item", () => {
      const observation = (phase: string, extra: Record<string, unknown> = {}) => ({ public_path: "checklist_holding_the_release_review_item", handle_type: "WorkItemHandle", lifecycle_kind: "durable_control", state: { kind: "work_item", identity: { context_id: "c", work_item_id: "work:a" }, reference: "present", summary: "work_item handle is present", details: { phase, availability: "not_runnable", goal: "Write the checklist", ...extra } } });
      const transition = [{ work_item_id: "work:a", transition: "completed" }] as DashboardRunStepView["work_item_transitions"];

      it("merges a Handle restating a transition into one row named by the goal", async () => {
        const dialog = await openPane(7, t("workbench.stepDialog.variablesHeading"), { step: { work_item_transitions: transition }, context: { handles_diff: { items: [{ public_path: "checklist_holding_the_release_review_item", kind: "changed", previous: observation("active"), current: observation("completed") }], omitted_count: 0 } } });
        expect([...dialog.querySelectorAll(".step-change-name")].map((item) => item.textContent)).toEqual(["Write the checklist"]);
        expect(dialog.querySelector(".step-change s")).toBeNull();
        expect(dialog.querySelector(".step-change-value")?.textContent).toContain("→");
      });

      it("keeps a Handle row that states more than the transition, reading its changed fields", async () => {
        const dialog = await openPane(7, t("workbench.stepDialog.variablesHeading"), { step: { work_item_transitions: transition }, context: { handles_diff: { items: [{ public_path: "item", kind: "changed", previous: observation("active", { ref_count: 1 }), current: observation("completed", { ref_count: 2 }) }], omitted_count: 0 } } });
        expect(dialog.querySelectorAll(".step-change")).toHaveLength(2);
        const struck = dialog.querySelector(".step-change s")?.textContent;
        expect(struck).toContain("1");
        expect(struck).not.toBe(dialog.querySelector(".step-change s + span")?.textContent);
      });
    });

    it("never strikes through a value equal to its successor and names long rows by tooltip", async () => {
      const same = { public_path: "browser", handle_type: "Browser", lifecycle_kind: "resource", state: { identity: {}, kind: "browser", reference: "present", summary: "open" } };
      const dialog = await openPane(7, t("workbench.stepDialog.variablesHeading"), { context: { handles_diff: { items: [{ public_path: "browser", kind: "changed", previous: same, current: same }], omitted_count: 0 }, variables_diff: { items: [variable("unchanged_text", "changed", "str", "same", "same")] } } });
      expect(dialog.querySelectorAll(".step-change")).toHaveLength(2);
      expect(dialog.querySelector(".step-change s")).toBeNull();
      expect([...dialog.querySelectorAll(".step-change-name")].map((item) => item.hasAttribute("data-tooltip-truncated") ? item.textContent : null)).toEqual(["unchanged_text", "browser"]);
    });

    it("keeps a removed name's last value on its row", async () => {
      const dialog = await openPane(7, t("workbench.stepDialog.variablesHeading"), { context: { variables_diff: { items: [variable("gone", "removed", "int", "9", null)] } } });
      expect(dialog.querySelector(".step-change-mark")?.textContent).toBe("−");
      expect(dialog.querySelector(".step-change-value")?.textContent).toBe("9");
    });

    it("names a Work change by the goal this Step read and leads to it", async () => {
      const dialog = await openPane(7, t("workbench.stepDialog.variablesHeading"), { step: { work_item_transitions: [{ work_item_id: "work:a", transition: "created" }] as DashboardRunStepView["work_item_transitions"] }, context: { work_items: [{ work_item_id: "work:a", goal: "Compare the prices", active_wait: null, availability: "runnable", done_when: [], phase: "active", prerequisite_goals: [], ref_role_counts: [] }] } });
      expect(dialog.querySelector(".step-change-name")?.textContent).toBe("Compare the prices");
      await act(async () => dialog.querySelector<HTMLButtonElement>(".step-change-row")?.click());
      await act(async () => button(t("workbench.stepDialog.openChange"))?.click());
      expect(navigate).toHaveBeenLastCalledWith({ ...target, runId: null }, "progress", { kind: "work_item", workItemId: "work:a" });
    });

    it("states a recording without changes differently from a Step that changed nothing", async () => {
      const dialog = await openPane(7, t("workbench.stepDialog.variablesHeading"));
      expect(dialog.querySelector(".step-detail-changes .step-empty")?.textContent).toBe(t("workbench.stepDialog.noChanges"));
      await act(async () => root.unmount());
      root = createRoot(host);
      const unrecorded = await openPane(7, t("workbench.stepDialog.variablesHeading"), { context: { namespace_diff_unavailable_reason: "recorded_before_own_observation" } });
      expect(unrecorded.querySelector(".step-detail-changes .step-empty")?.textContent).toBe(t("workbench.stepDialog.changesNotRecorded"));
    });
  });

  describe("states", () => {
    it("heads the right pane with a failure's reason and marks its line, dimming what never ran", async () => {
      const dialog = await open(FAILED_AT, { detail: { terminal_error: { category: "execution_failed", summary: "KeyError: 'svc'", location: "<agent>:2", executed_line_count: 1 } } });
      const alert = dialog.querySelector(".step-detail-output")?.firstElementChild;
      expect(alert?.getAttribute("role")).toBe("alert");
      expect(alert?.textContent).toContain("KeyError: 'svc'");
      expect(alert?.textContent).toContain(t("personal.pageStatus.failedAtLine", { line: 2 }));
      expect(dialog.querySelector("[data-code-line='2']")?.classList).toContain("is-raised");
      expect(dialog.querySelector("[data-code-line='3']")?.classList).toContain("is-unrun");
      expect(dialog.querySelector("[data-code-line='1']")?.className).toBe("code-block-line");
    });

    it("marks no line for a failure that names none", async () => {
      const dialog = await open(FAILED_AT, { detail: { canonical_code: "a = 1\n", terminal_error: { category: "execution_failed", summary: "Provider failed", location: "step-7" } } });
      expect(dialog.querySelector(".step-detail-failure")?.textContent).toContain("Provider failed");
      expect(dialog.querySelector(".is-raised")).toBeNull();
    });

    it("states a running Step as running, with no empty result posing as an answer", async () => {
      const dialog = await openPane(7, t("workbench.stepDialog.runDetails"), { phase: "running", step: { status: "active", inference_ms: null, exec_ms: null, settled_at: null, input_tokens: 0, output_tokens: 0 }, detail: { status: "active", canonical_code: null, text_output: null } });
      expect(dialog.querySelector(".step-detail-code .step-empty")?.textContent).toBe(t("workbench.stepDialog.codeNotYet"));
      expect(dialog.querySelector(".step-run-meta-facts .step-status-state")?.textContent).toBe(t("workbench.stepDetailInspector.stepStatusActive"));
      await act(async () => tab(t("workbench.stepDialog.outputHeading"))?.click());
      expect(dialog.querySelector(".step-detail-output .step-empty")?.textContent).toBe(t("workbench.stepDetailInspector.stepExecutionInProgress"));
      await act(async () => tab(t("workbench.stepDialog.variablesHeading"))?.click());
      expect(dialog.querySelector(".step-detail-changes .step-empty")?.textContent).toBe(t("workbench.stepDialog.changesNotYet"));
      expect(streamed.mock.lastCall?.[0]).not.toBeNull();
    });

    it("watches the Run for news only while it is live", async () => {
      await open(7);
      expect(streamed.mock.lastCall?.[0]).toBeNull();
    });

    it("clamps long output and expands it", async () => {
      const dialog = await open(7, { detail: { text_output: { text: "x".repeat(400), total_characters: 400, omitted_characters: 0 } } });
      expect(dialog.querySelector(".step-detail-output-text")?.classList).toContain("is-clamped");
      await act(async () => button(t("workbench.stepDialog.expand"))?.click());
      expect(dialog.querySelector(".step-detail-output-text")?.classList).not.toContain("is-clamped");
    });

    it("omits the token facts for a Step no Provider billed", async () => {
      const dialog = await openPane(7, t("workbench.stepDialog.runDetails"), { step: { input_tokens: 0, output_tokens: 0, cached_input_tokens: 0 } });
      const labels = [...dialog.querySelectorAll(".step-run-meta-grid dt")].map((item) => item.textContent);
      expect(labels).toEqual([t("workbench.stepDialog.metaStart"), t("workbench.stepDialog.metaDuration"), t("workbench.stepDialog.metaModel")]);
    });
  });

  it("swaps the right pane to Run details: open sections, then the collapsed records", async () => {
    const dialog = await open(7);
    expect(dialog.querySelector(".step-detail-records")).toBeNull();
    await act(async () => tab(t("workbench.stepDialog.runDetails"))?.click());
    expect(dialog.querySelector(".step-detail")?.getAttribute("data-pane")).toBe("records");
    expect(dialog.querySelector(".step-detail-output")).toBeNull();
    const headings = [...dialog.querySelectorAll(".step-run-heading")].map((item) => item.firstChild?.textContent);
    expect(headings).toEqual([t("workbench.stepDetailInspector.mailboxHeading"), t("workbench.stepDetailInspector.observationHeading")]);
    const collapsed = [...dialog.querySelectorAll<HTMLDetailsElement>(".step-records-collapsed > details")];
    expect(collapsed.map((item) => item.querySelector(".step-block-label")?.textContent)).toEqual([t("workbench.stepDetailInspector.fullContextHeading"), t("workbench.stepDetailInspector.stepIdentityLabel")]);
    expect(collapsed.map((item) => item.open)).toEqual([false, false]);
    await act(async () => tab(t("workbench.stepDialog.outputHeading"))?.click());
    expect(dialog.querySelector(".step-detail-records")).toBeNull();
  });

  it("follows the tabs through the one pane key, keeping it across Steps", async () => {
    const dialog = await open(7);
    await act(async () => tab(t("workbench.stepDialog.variablesHeading"))?.click());
    expect(dialog.querySelector(".step-detail")?.getAttribute("data-pane")).toBe("changes");
    expect(tab(t("workbench.stepDialog.variablesHeading"))?.getAttribute("aria-selected")).toBe("true");
    await act(async () => tab(t("workbench.stepDialog.variablesHeading"))?.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true })));
    expect(dialog.querySelector(".step-detail")?.getAttribute("data-pane")).toBe("records");
    expect(select).not.toHaveBeenCalled();
    await act(async () => root.render(wrap(<StepDetailDialog target={target} stepId={stepId(8)} onNavigate={navigate} onClose={close} onSelectStep={select} />)));
    await loaded(8);
    expect(document.querySelector(".step-detail")?.getAttribute("data-pane")).toBe("records");
  });

  describe("Run details", () => {
    const call = (key: string, line: number | null, status = "succeeded") => ({ invocation_key: key, name: `me.tool_${key}`, status, args_excerpt: `{"key": "${key}"}`, result_excerpt: "{}", source_line: line, duration_ms: 42, async_results: [] });

    it("states each call as a card and locates its line in the code, clearing it on a second press", async () => {
      const dialog = await openPane(7, t("workbench.stepDialog.runDetails"), { step: { tool_calls: [call("a", 2), call("b", null, "failed")] } as Partial<DashboardRunStepView> });
      const cards = [...dialog.querySelectorAll<HTMLElement>(".step-tool-card")];
      expect(cards.map((card) => card.querySelector(".step-tool-call-name")?.textContent)).toEqual(["me.tool_a", "me.tool_b"]);
      expect(cards[0]?.querySelector(".step-tool-call-line")?.textContent).toBe(t("workbench.stepDetailInspector.sourceLineTemplate", { line: 2 }));
      expect(cards[0]?.querySelector(".step-tool-card-excerpts code")?.textContent).toBe('{"key": "a"}');
      expect(cards[1]?.querySelector(".step-tool-call-outcome")?.classList).toContain("is-failed");
      expect(cards[1]?.querySelector(".step-tool-card-main")?.hasAttribute("aria-pressed")).toBe(false);
      const main = cards[0]?.querySelector<HTMLButtonElement>("button.step-tool-card-main");
      await act(async () => main?.click());
      expect(dialog.querySelector("[data-code-line='2']")?.classList).toContain("is-highlighted");
      expect(main?.getAttribute("aria-pressed")).toBe("true");
      await act(async () => main?.click());
      expect(dialog.querySelector(".is-highlighted")).toBeNull();
    });

    it("lists variables and Handles apart, marking what this Step added or changed", async () => {
      const handle = (summary: string) => ({ public_path: "item", handle_type: "WorkItem", lifecycle_kind: "durable_control", state: { identity: {}, kind: "work_item", reference: "present", summary } });
      const dialog = await openPane(7, t("workbench.stepDialog.runDetails"), { context: {
        live_variables: [{ public_path: "log_text", value_type: "str", bounded_value_excerpt: "'line'", estimated_bytes: 6 }, { public_path: "total", value_type: "int", bounded_value_excerpt: "1", estimated_bytes: 4 }],
        variables_diff: { items: [{ public_path: "counts", kind: "added", type_label: "Counter", previous_excerpt: null, current_excerpt: "Counter()" }, { public_path: "total", kind: "changed", type_label: "int", previous_excerpt: "1", current_excerpt: "2" }] },
        live_handles: [handle("waiting")],
        handles_diff: { items: [{ public_path: "item", kind: "changed", previous: handle("waiting"), current: handle("active") }], omitted_count: 0 },
      } });
      const lists = [...dialog.querySelectorAll(".step-held-list")].map((list) => ({
        label: list.querySelector(".step-held-label")?.textContent,
        rows: [...list.querySelectorAll(".step-held-row")].map((row) => [row.querySelector(".step-held-name")?.textContent, row.querySelector(".step-held-preview")?.textContent, row.querySelector(".step-held-mark")?.className ?? null]),
      }));
      expect(lists).toEqual([
        { label: t("workbench.stepDialog.stateVariables"), rows: [["counts", "Counter()", "step-held-mark is-new"], ["log_text", "'line'", null], ["total", "2", "step-held-mark is-changed"]] },
        { label: t("workbench.stepDialog.stateHandles"), rows: [["item", "active", "step-held-mark is-changed"]] },
      ]);
      await act(async () => dialog.querySelector<HTMLButtonElement>("button.step-held-row:nth-of-type(2)")?.click());
      expect(navigate).toHaveBeenCalled();
    });

    it("reads a return not taken as a plain note, not a failure", async () => {
      const summary = "Return not taken at line 2: the Step holding this return produced output not yet read.";
      const dialog = await open(7, { step: { status: "partial" }, detail: { status: "partial", terminal_error: { category: "execution_failed", summary, location: "agent_code:2", executed_line_count: 1 } } });
      expect(dialog.querySelector("[role='alert']")).toBeNull();
      expect(dialog.querySelector(".step-detail-output")?.firstElementChild?.matches(".step-detail-note")).toBe(true);
      expect(dialog.querySelector(".step-detail-note")?.textContent).toBe(t("workbench.stepDialog.returnNotTaken", { line: 2 }));
      expect(dialog.querySelector(".is-raised, .is-unrun")).toBeNull();
      await act(async () => tab(t("workbench.stepDialog.runDetails"))?.click());
      const identifiers = [...dialog.querySelectorAll(".step-identity-grid dd")].map((item) => item.textContent);
      expect(identifiers).toContain(summary);
    });
  });
});
