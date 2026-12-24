// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { DashboardCodeRunFilesView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { CodeRunFiles } from "./CodeRunFiles";

const files = DashboardCodeRunFilesView.parse({ context_id: "work", code_run_id: "code_run", touched_file_count: 1, touched_files_truncated: false, touched_files: [{ path: "/recorded/report.md", touch_count: 1, directions: ["write"], operation_ids: ["operation-1"], location: { root: "workspace", relative_path: "report.md", source_context_id: "source" } }], changes: [{ path: "/recorded/report.md", kind: "diff", operation_ids: ["operation-1"], diff: { path: "/recorded/report.md", old_text: null, new_text: "Recorded report" }, no_diff_reason: null }] });

async function render(value: typeof files, onOpenFile = vi.fn()) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(async () => root.render(<CodeRunFiles files={value} onOpenFile={onOpenFile} />));
  return { container, onOpenFile, close: () => act(async () => root.unmount()) };
}

describe("the files a CodeRun touched", () => {
  it("opens a touched file where it was recorded and states a genuine absent before-state", async () => {
    const view = await render(files);
    expect(view.container.textContent).toContain("/recorded/report.md");
    expect(view.container.textContent).toContain(t("personal.noPriorFile"));
    expect(view.container.textContent).toContain("Recorded report");
    const link = [...view.container.querySelectorAll("button")].find((button) => button.textContent === t("personal.views.files"));
    await act(async () => link?.click());
    expect(view.onOpenFile).toHaveBeenCalledWith(files.touched_files[0]?.location);
    await view.close();
  });

  it("states a captured change without text instead of fabricating an empty diff", async () => {
    const view = await render({ ...files, changes: [{ path: "binary", kind: "change_no_diff", operation_ids: ["operation-2"], diff: null, no_diff_reason: "not_utf8" }] });
    expect(view.container.textContent).toContain(t("personal.captureStatus.not_utf8"));
    expect(view.container.textContent).not.toContain(t("personal.noPriorFile"));
    await view.close();
  });

  it("states when the recorded list is bounded", async () => {
    const view = await render({ ...files, touched_file_count: 40, touched_files_truncated: true });
    expect(view.container.textContent).toContain(t("workbench.files.truncated", { shown: 1, total: 40 }));
    await view.close();
  });
});
