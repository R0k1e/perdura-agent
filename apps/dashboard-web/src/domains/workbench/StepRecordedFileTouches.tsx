import { Text } from "@/primitives/StyleUtilities";
import { Question } from "@phosphor-icons/react";
import type { DashboardWorkspaceEvidenceViewOutput, DashboardRecordedFileTouchOutput, DashboardRecordedFileLocationOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { fileCodeView } from "@/primitives/fileCodeView";
import { CodeBlock } from "@/primitives/CodeBlock";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { Button } from "@/primitives/Button";
import { tooltip } from "@/primitives/tooltip";
import { formatTime } from "./format";

function directionLabel(direction: string): string {
  return direction === "read"
    ? t("workbench.stepDetailInspector.recordedFileTouchRead")
    : direction === "write"
      ? t("workbench.stepDetailInspector.recordedFileTouchWrite")
      : direction;
}

function locationLabel(row: DashboardRecordedFileTouchOutput): string {
  const root = row.location?.root ?? null;
  const owner = row.location?.source_context_id ?? null;
  if (root === null || owner === null) {
    return t("workbench.stepDetailInspector.recordedFileTouchNoCurrentRoot");
  }
  return t("workbench.stepDetailInspector.recordedFileTouchOwnerTemplate", {
    owner,
    root,
  });
}

function RecordedFileTouchRow({ row, onOpenFile }: { row: DashboardRecordedFileTouchOutput; onOpenFile: (location: DashboardRecordedFileLocationOutput) => void }) {
  const directions = row.directions ?? [];
  return (
    <div data-touch-path={row.path}>
      <div>
        <code>{row.path}</code>{row.location === null ? null : <Button variant="ghost" size="sm" onClick={() => { if (row.location !== null) onOpenFile(row.location); }}>{t("personal.views.files")}</Button>}
        <span>×{row.touch_count}</span>
      </div>
      <div>
        <span>
          {directions.length === 0
            ? t("workbench.stepDetailInspector.recordedFileTouchUnknown")
            : directions.map(directionLabel).join(" · ")}
        </span>
        <span>{locationLabel(row)}</span>
        <DisclosurePanel summary={t("personal.operationEvidence")}>{row.operation_ids.map((id) => <code key={id}>{id}</code>)}</DisclosurePanel>
      </div>
    </div>
  );
}

export function StepRecordedFileTouches({ activity, onOpenFile }: { activity: DashboardWorkspaceEvidenceViewOutput; onOpenFile: (location: DashboardRecordedFileLocationOutput) => void }) {
  const resolvedActivity = activity;
  const touchedFiles = resolvedActivity.touched_files ?? [];
  return (
    <DisclosurePanel
      className="step-recorded-file-touches"
      summary={
        <>
          <Text role="metadata" weight="regular" className="step-block-label">{t("workbench.stepDetailInspector.recordedFileTouchesHeading")}</Text>
          <Text role="metadata" className="step-block-count">{t("workbench.stepDetailInspector.recordedFileTouchesCountTemplate", { count: resolvedActivity.touched_file_count })}</Text>
        </>
      }
    >
        <Button
          className="step-recorded-file-touches-help"
          variant="icon"
          {...tooltip(
            t("workbench.stepDetailInspector.recordedFileTouchesHelpTemplate", {
              time: formatTime(resolvedActivity.observed_at),
            }),
          )}
        >
          <span aria-hidden="true">
            <Question size={12} weight="bold" />
          </span>
        </Button>
      {touchedFiles.length === 0 ? (
        <Text as="p" role="supporting" className="step-empty">
          {t("workbench.stepDetailInspector.recordedFileTouchesEmpty")}
        </Text>
      ) : (
        <div>
          {touchedFiles.map((row) => (
            <RecordedFileTouchRow key={row.path} row={row} onOpenFile={onOpenFile} />
          ))}
        </div>
      )}
      {resolvedActivity.touched_files_truncated ? (
        <p>
          {t("workbench.stepDetailInspector.recordedFileTouchesTruncatedTemplate", {
            shown: touchedFiles.length,
            total: resolvedActivity.touched_file_count,
          })}
        </p>
      ) : null}
      {activity.captured_changes.map((change) => <DisclosurePanel key={change.path} summary={change.path}>
        {change.kind === "diff" && change.diff != null ? <>
          <h3>{t("personal.fileBefore")}</h3>{change.diff.old_text === null ? <p>{t("personal.noPriorFile")}</p> : <CodeBlock code={change.diff.old_text} {...fileCodeView(change.path)} />}
          <h3>{t("personal.fileAfter")}</h3><CodeBlock code={change.diff.new_text} {...fileCodeView(change.path)} />
        </> : <p>{change.no_diff_reason == null ? t("personal.captureReasonUnknown") : t(`personal.captureStatus.${change.no_diff_reason}`)}</p>}
        <DisclosurePanel summary={t("personal.operationEvidence")}>{change.operation_ids.map((id) => <code key={id}>{id}</code>)}</DisclosurePanel>
      </DisclosurePanel>)}
    </DisclosurePanel>
  );
}
