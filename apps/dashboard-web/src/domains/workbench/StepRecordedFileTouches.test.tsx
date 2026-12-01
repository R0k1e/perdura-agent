// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { DashboardWorkspaceEvidenceView } from "@/generated/ui/schemas";
import { StepRecordedFileTouches } from "./StepRecordedFileTouches";

const evidence = DashboardWorkspaceEvidenceView.parse({ context_id: "work", run_id: "run", step_id: "step", cursor: "cursor", observed_at: 1, touched_file_count: 1, touched_files_truncated: false, touched_files: [{ path: "/recorded/report.md", touch_count: 1, directions: ["write"], operation_ids: ["operation-1"], location: { root: "workspace", relative_path: "report.md", source_context_id: "source" } }], captured_changes: [{ path: "/recorded/report.md", kind: "diff", operation_ids: ["operation-1"], diff: { path: "/recorded/report.md", old_text: null, new_text: "Recorded report" }, no_diff_reason: null }] });

describe("native recorded file evidence", () => {
  it("preserves the source location, operation join and genuine absent before-state", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const open = vi.fn();
    await act(async () => root.render(<StepRecordedFileTouches activity={evidence} onOpenFile={open} />));
    expect(container.textContent).toContain("source");
    expect(container.textContent).toContain("operation-1");
    expect(container.textContent).toContain("No prior file existed.");
    expect(container.textContent).toContain("Recorded report");
    const link = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Files");
    await act(async () => link?.click());
    expect(open).toHaveBeenCalledWith(evidence.touched_files[0]?.location);
    await act(async () => root.unmount());
  });
  it("states a captured change without text instead of fabricating an empty diff", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<StepRecordedFileTouches activity={{ ...evidence, captured_changes: [{ path: "binary", kind: "change_no_diff", operation_ids: ["operation-2"], diff: null, no_diff_reason: "not_utf8" }] }} onOpenFile={vi.fn()} />));
    expect(container.textContent).toContain("not UTF-8 text");
    expect(container.textContent).not.toContain("No prior file existed.");
    await act(async () => root.unmount());
  });
});
