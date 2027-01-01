// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Locale, getLocale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { AttentionList } from "./AttentionPanel";
import { buildVerdict } from "./ObservabilityVerdict";
import type { DashboardAttentionListResponseOutput } from "@/generated/ui/schemas";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const reachable: DashboardAttentionListResponseOutput[number] = {
  context_id: "context-7",
  inference_id: "run-3",
  inference_name: "reconcile august report",
  kind: "operation_failure",
  severity: "error",
  subject: "file.show",
  summary: "no such file under the Context mount",
  superseded: false,
  occurrence_count: 2,
  first_occurred_at: 1_770_000_000,
  last_occurred_at: 1_770_000_002,
  latest_code_run_number: 3,
  latest_code_run_id: "opaque-code-run",
};

const unowned: DashboardAttentionListResponseOutput[number] = {
  context_id: null,
  inference_id: null,
  kind: "diagnostic",
  severity: "warning",
  subject: "sandbox.restart",
  summary: "sandbox restarted",
  superseded: false,
  occurrence_count: 1,
  first_occurred_at: null,
  last_occurred_at: null,
  latest_code_run_number: null,
};

async function render(groups: DashboardAttentionListResponseOutput, onSelect: () => void) {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <AttentionList
        groups={groups}
        onSelect={onSelect}
        runLabels={new Map()}
      />,
    );
  });
  return { container, root };
}

describe("AttentionList", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = false;
    document.body.replaceChildren();
  });

  it("states repetition as a count on one row rather than repeated rows", async () => {
    const { container, root } = await render([reachable], vi.fn());
    expect(container.querySelectorAll(".attention-row")).toHaveLength(1);
    expect(container.textContent).toContain("×2");
    expect(container.textContent).toContain("reconcile august report");
    await act(async () => root.unmount());
  });

  it("opens the Inference and the CodeRun the newest occurrence was recorded at", async () => {
    const onSelect = vi.fn();
    const { container, root } = await render([reachable], onSelect);
    const row = container.querySelector(".attention-row");
    await act(async () => (row as HTMLButtonElement).click());
    expect(onSelect).toHaveBeenCalledWith({
      contextId: "context-7",
      inferenceId: "run-3",
      codeRunId: "opaque-code-run",
    });
    expect(container.textContent).toContain(t("personal.codeRunNumber", { number: 4 }));
    await act(async () => root.unmount());
  });

  it("states a group that named no Inference and gives it nothing to activate", async () => {
    const onSelect = vi.fn();
    const { container, root } = await render([unowned], onSelect);
    expect(container.textContent).toContain("sandbox.restart");
    expect(container.querySelectorAll("button")).toHaveLength(0);
    await act(async () => root.unmount());
  });

  it("renders an unknown clock as unknown rather than substituting one", async () => {
    const { container, root } = await render([unowned], vi.fn());
    expect(container.textContent).toContain("—");
    await act(async () => root.unmount());
  });

  it("says so when nothing needs handling", async () => {
    const { container, root } = await render([], vi.fn());
    expect(container.textContent).toContain("Nothing needs handling");
    await act(async () => root.unmount());
  });
});

describe("AttentionList in the reader's language", () => {
  const recorded = "The model request failed.";
  const groups: DashboardAttentionListResponseOutput = [
    { ...reachable, kind: "code_run_error", subject: recorded, summary: recorded, error_category: "execution_failed", provider_code: "unavailable", attempts: 3 },
    { ...reachable, kind: "code_run_error", subject: "boom", summary: "ValueError: boom", error_category: "execution_failed", inference_id: "run-1", superseded: true },
    { ...reachable, kind: "inference_error", subject: recorded, summary: recorded, inference_id: "run-2", provider_code: "unavailable", latest_code_run_id: null, latest_code_run_number: null },
    { ...reachable, summary: "FileNotFoundError: no such file under the Context mount" },
    { ...reachable, kind: "diagnostic", subject: "inference.failed", summary: "inference failed: provider unavailable", diagnostic_code: "inference.failed", provider_code: "unavailable" },
    { ...unowned, severity: "error", subject: "sandbox.restart", summary: "sandbox restarted after a crash", diagnostic_code: "sandbox.restart" },
    { ...unowned, kind: "context_unavailable", severity: "error", subject: "definition_pin_unavailable", summary: "Context context-9 cannot open: definition_pin_unavailable", cause: "definition_pin_unavailable", unavailable_context_id: "context-9" },
    { ...unowned, kind: "input_waits", severity: "error", subject: "m_task", summary: "What a delegated task sent back is not used: the stored delegation m_task is damaged" },
  ];

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = false;
    document.body.replaceChildren();
  });

  it("words every label and sentence in Chinese from the typed codes", async () => {
    const previous = getLocale();
    setLocale(Locale.ZH_CN);
    try {
      const { container, root } = await render(groups, vi.fn());
      const shown = container.textContent ?? "";
      for (const group of groups) expect(shown).not.toContain(group.summary);
      // What remains Latin is an identifier the record named: a run or a tool.
      const words = [...container.querySelectorAll(".attention-row")]
        .flatMap(row => [...row.querySelectorAll(".attention-title, .attention-where > span")])
        .map(node => (node.textContent ?? "").replaceAll("file.show", ""));
      for (const text of words) expect(text).not.toMatch(/[A-Za-z]{2,}/);
      await act(async () => root.unmount());
    } finally {
      setLocale(previous);
    }
  });

  it("lists a superseded failure as history that no count includes", async () => {
    const { container, root } = await render(groups, vi.fn());
    expect(container.querySelectorAll(".attention-row")).toHaveLength(groups.length);
    expect(container.querySelectorAll(".attention-superseded")).toHaveLength(1);
    const verdict = buildVerdict({ health: undefined, stats: undefined, attention: groups });
    const outstanding = groups.filter(group => group.superseded !== true);
    expect(verdict.errorGroupCount).toBe(outstanding.filter(group => group.severity === "error").length);
    expect(verdict.targets).toHaveLength(outstanding.filter(group => group.severity === "error").length);
    await act(async () => root.unmount());
  });
});
