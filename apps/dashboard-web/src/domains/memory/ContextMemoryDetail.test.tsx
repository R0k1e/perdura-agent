// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { ContextMemoryConceptDetail } from "./ContextMemoryDetail";

const memoryState = vi.hoisted(() => ({
  concept: {
    isPending: false,
    isError: false,
    error: null,
    data: {
      path: "preferences/report-format.md",
      title: "Report format",
      description: "Use when producing any report",
      content: "Reports are one-page PDFs with the summary table first.",
      tags: [],
      markers: ["stale since 2026-01-01"],
      generated_by: "process:job-job-a/task-task-1",
      generated_at: "2026-09-30T08:00:00Z",
    },
  } as Record<string, unknown>,
}));

vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: {} }) }));

vi.mock("./contextMemoryQueries", () => ({
  useContextMemoryConceptQuery: () => memoryState.concept,
}));

async function render(element: React.ReactElement) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(element);
  });
  return container;
}

describe("Context memory detail", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    setLocale(Locale.EN);
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("states a concept's body, its status and the Job that last wrote it", async () => {
    const container = await render(
      <ContextMemoryConceptDetail target={{ connectionId: "remote", contextId: "memory-owner", inferenceId: null }} path="preferences/report-format.md" />,
    );
    const text = container.textContent ?? "";

    expect(text).toContain("Reports are one-page PDFs with the summary table first.");
    expect(text).toContain("[stale since 2026-01-01]");
    expect(text).toContain("process:job-job-a/task-task-1");
  });
  it("retains a recorded update time when the writer is unknown", async () => {
    const original = memoryState.concept;
    memoryState.concept = { isPending: false, isError: false, data: { description: "Recorded preference", content: "Keep citations", markers: [], generated_by: null, generated_at: "2026-09-30T08:00:00Z" } };
    const container = await render(<ContextMemoryConceptDetail target={{ connectionId: "remote", contextId: "memory-owner", inferenceId: null }} path="preference.md" />);
    expect(container.textContent).toContain(t("personal.memoryWrittenAt", { instant: formatAbsoluteInstant(Date.parse("2026-09-30T08:00:00Z") / 1000) }));
    memoryState.concept = original;
  });
});
