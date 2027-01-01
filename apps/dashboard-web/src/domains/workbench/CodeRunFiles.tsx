import { Text } from "@/primitives/StyleUtilities";
import type { DashboardCodeRunFilesViewOutput, DashboardRecordedFileTouchOutput, DashboardRecordedFileLocationOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { fileCodeView } from "@/primitives/fileCodeView";
import { CodeBlock } from "@/primitives/CodeBlock";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { Button } from "@/primitives/Button";

function directionLabel(direction: string): string {
  return direction === "read"
    ? t("workbench.files.read")
    : direction === "write"
      ? t("workbench.files.write")
      : direction;
}

function FileRow({ row, onOpenFile }: { row: DashboardRecordedFileTouchOutput; onOpenFile: (location: DashboardRecordedFileLocationOutput) => void }) {
  const directions = row.directions ?? [];
  return (
    <div className="code-run-file" data-touch-path={row.path}>
      <code>{row.path}</code>
      <Text role="metadata">{directions.length === 0 ? t("workbench.files.unknown") : directions.map(directionLabel).join(" · ")} ×{row.touch_count}</Text>
      {row.location === null ? null : <Button variant="ghost" size="sm" onClick={() => { if (row.location !== null) onOpenFile(row.location); }}>{t("personal.views.files")}</Button>}
    </div>
  );
}

/** The files a CodeRun's Operations named, and what each captured write changed. */
export function CodeRunFiles({ files, onOpenFile }: { files: DashboardCodeRunFilesViewOutput; onOpenFile: (location: DashboardRecordedFileLocationOutput) => void }) {
  if (files.touched_file_count === 0 && files.changes.length === 0) return null;
  return (
    <section className="code-run-files">
      <h3 className="perdura-text-label perdura-text-semibold code-run-heading">{t("workbench.files.heading")}<small>{files.touched_file_count}</small></h3>
      {files.touched_files.map((row) => <FileRow key={row.path} row={row} onOpenFile={onOpenFile} />)}
      {files.touched_files_truncated ? <Text as="p" role="metadata">{t("workbench.files.truncated", { shown: files.touched_files.length, total: files.touched_file_count })}</Text> : null}
      {files.changes.map((change) => <DisclosurePanel key={change.path} summary={t("workbench.files.change", { path: change.path })}>
        {change.kind === "diff" && change.diff != null ? <>
          <h4>{t("personal.fileBefore")}</h4>{change.diff.old_text === null ? <p>{t("personal.noPriorFile")}</p> : <CodeBlock code={change.diff.old_text} {...fileCodeView(change.path)} />}
          <h4>{t("personal.fileAfter")}</h4><CodeBlock code={change.diff.new_text} {...fileCodeView(change.path)} />
        </> : <p>{change.no_diff_reason == null ? t("personal.captureReasonUnknown") : t(`personal.captureStatus.${change.no_diff_reason}`)}</p>}
      </DisclosurePanel>)}
    </section>
  );
}
