import { Cluster, Grid, Inline, Text } from "@/primitives/StyleUtilities";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { RunningDuration } from "@/primitives/RunningDuration";
import { ResourceAttachment } from "@/domains/files/ResourceAttachment";
import { stepNumber } from "@/infra/stepNumber";
import { CodeBlock } from "@/primitives/CodeBlock";
import { formattedJsonList, submissionFields } from "./submissionFields";
import type { DashboardContextResultViewOutput, DashboardRunDetailViewOutput, DashboardRunStepView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { DetailActionRow, PageHeader, RowList } from "@/primitives/DashboardLayout";
import { Button } from "@/primitives/Button";
import { MarkdownBlock, markdownSummary } from "@/primitives/MarkdownBlock";
import { Select } from "@/primitives/Select";
import { saveBlob } from "@/primitives/useDownloadFile";
import { PreviewCopyMenu } from "@/primitives/dialog/PreviewCopyMenu";
import type { ReactNode } from "react";
import { ProductSection } from "@/shell/ProductPage";
import { SectionEmptyNote } from "@/primitives/SectionEmptyNote";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { DownloadSimple, Package } from "@phosphor-icons/react";
import { hint } from "@/primitives/tooltip";
import { formatAbsoluteInstant, formatClockInstant } from "@/primitives/timeFormat";
import { formatMeasuredWallTime, formatTokenCount, isFailedStepStatus, measuredStepDurationMs } from "@/domains/workbench/format";
import { runStatus } from "./pageStatus";

/** A results page with nothing delivered yet: when results will appear, and a recovery where one exists. */
export function ResultsEmptyState({ title = t("personal.resultsEmptyTitle"), body, action }: { title?: string; body?: string; action?: ReactNode }) {
  return <SurfaceEmptyState icon={<Package aria-hidden="true" size={24} />} title={title} body={body} action={action} />;
}

/** A JSON body reads as its named fields; every other body is a document. */
function SubmissionBody({ text }: { text: string }) {
  const fields = submissionFields(text);
  if (fields !== null) return <Grid as="dl" columns="implicit" className="personal-submission-reader-fields">{fields.map(field => <div key={field.name}><dt>{field.name}</dt><dd>{field.structured ? <CodeBlock code={field.value} language="json" /> : field.value}</dd></div>)}</Grid>;
  const list = formattedJsonList(text);
  return list === null ? <MarkdownBlock text={text} /> : <CodeBlock code={list} language="json" />;
}

/** A leading heading that says exactly what the dialog's title already says would say it twice. */
export function submissionBodyText(title: string, text: string): string {
  const body = text.trimStart();
  const firstLineEnd = body.indexOf("\n");
  const firstLine = firstLineEnd < 0 ? body : body.slice(0, firstLineEnd);
  if (!/^#{1,6}\s/u.test(firstLine) || markdownSummary(firstLine).trim() !== title.trim()) return text;
  return firstLineEnd < 0 ? "" : body.slice(firstLineEnd + 1).trimStart();
}

/** The dialog's head: the result's own title, then its version, time, source and actions on one row. */
/** Who and when: the identity line of a result, with no control in it. */
export function WorkSubmissionHead({ submission, sourceLabel }: {
  submission: DashboardContextResultViewOutput;
  sourceLabel: string | null;
}) {
  return <Grid columns="implicit" gap="normal" className="result-dialog-head">
    <h2>{submission.title}</h2>
    <Cluster wrap="nowrap" className="perdura-text-metadata result-dialog-meta">
      <time dateTime={new Date(submission.committed_at * 1000).toISOString()}>{formatAbsoluteInstant(submission.committed_at)}</time>
      {sourceLabel === null ? null : <Text role="metadata" truncate className="personal-submission-source">{sourceLabel}</Text>}
    </Cluster>
  </Grid>;
}

/** The controls of a result, carried in the dialog header: version, copy and download. */
export function WorkSubmissionActions({ submission, versions, onVersion, text }: {
  submission: DashboardContextResultViewOutput;
  versions: readonly DashboardContextResultViewOutput[];
  onVersion: (submission: DashboardContextResultViewOutput) => void;
  // The primary file's text, once read; copy and download act on that file.
  text: string | undefined;
}) {
  const latest = Math.max(...versions.map((version) => version.version), submission.version);
  const options = [...versions].sort((left, right) => right.version - left.version).map((version) => ({ value: version.result_id, label: t(version.version === latest ? "personal.resultVersionLatest" : "personal.resultVersion", { version: version.version }) }));
  const primary = submission.resources.find((resource) => resource.resource_id === submission.primary_resource_id);
  return <Inline as="span" align="center" gap="tight" className="result-dialog-actions">
    {options.length > 1 ? <Select ariaLabel={t("personal.resultVersionLabel")} emptyOptionsMessage={t("personal.resultVersionLabel")} placeholder={t("personal.resultVersionLabel")} options={options} value={submission.result_id} onChange={(submissionId) => { const version = versions.find((item) => item.result_id === submissionId); if (version !== undefined) onVersion(version); }} /> : null}
    {text === undefined || primary === undefined ? null : <>
      <PreviewCopyMenu text={text} label={t("personal.resultCopy")} copiedLabel={t("personal.resultCopied")} />
      <Button variant="icon" aria-label={t("personal.resultDownload")} {...hint(t("personal.resultDownload"))} onClick={() => saveBlob(new Blob([text], { type: primary.media_type ?? "text/plain" }), primary.name.split("/").at(-1) ?? primary.name)}><DownloadSimple aria-hidden="true" size={16} /></Button>
    </>}
  </Inline>;
}

type ResultFileLocation = NonNullable<DashboardContextResultViewOutput["resources"][number]["location"]>;

export function WorkSubmission({ submission, text, connectionId, onWorkItem, workItemLabel, onOpenFile, onOpenWorkspace }: {
  submission: DashboardContextResultViewOutput;
  // The primary file's text, once read; a result without one reads as its files.
  text: string | undefined;
  connectionId: string;
  onWorkItem: (workItemId: string) => void;
  workItemLabel: (workItemId: string, index: number) => string;
  onOpenFile: (location: ResultFileLocation) => void;
  onOpenWorkspace: () => void;
}) {
  const workItemId = submission.work_item_id;
  const body = text === undefined ? "" : submissionBodyText(submission.title, text);
  return <Grid as="article" columns="implicit" gap="loose" className="personal-submission-detail">
    {body === "" ? null : <SubmissionBody text={body} />}
    <Grid as="dl" columns="implicit" gap="tight" className="perdura-text-metadata result-dialog-rows">
      {submission.resources.map((resource) => <div key={resource.resource_id}>
        <dt>{t("personal.resultFile")}</dt>
        <dd className="result-dialog-path"><ResourceAttachment connectionId={connectionId} contextId={submission.context_id} resourceId={resource.resource_id} name={resource.location == null ? resource.name : `${t(`personal.fileRoots.${resource.location.root}`)}/${resource.location.relative_path}`} /></dd>
        {resource.location == null ? null : <dd><Button size="sm" variant="link" onClick={() => { if (resource.location != null) onOpenFile(resource.location); }}>{t("personal.resultViewInFiles")}</Button></dd>}
      </div>)}
      <div>
        <dt>{t("personal.resultFrom")}</dt>
        {workItemId === null ? null : <dd><Button size="sm" variant="link" onClick={() => onWorkItem(workItemId)}>{workItemLabel(workItemId, 0)}</Button></dd>}
        <dd><Button size="sm" variant="link" onClick={onOpenWorkspace}>{t("personal.openWorkspace")}</Button></dd>
      </div>
    </Grid>
  </Grid>;
}

/** The Steps a Run recorded, each with the Agent's own summary or the statement that it wrote none. */
export function RunStepRows({ steps, observedAt, receivedAt, onOpenStep }: { observedAt: number; receivedAt: number; steps: readonly DashboardRunStepView[]; onOpenStep: (stepId: string) => void }) {
  if (steps.length === 0) return <SectionEmptyNote statement={t("personal.noRunSteps")} />;
  return <RowList layout="divided">{steps.map((step) => {
    const duration = measuredStepDurationMs(step);
    return <DetailActionRow key={step.step_id} onOpen={() => onOpenStep(step.step_id)}
      title={<>{t("personal.stepNumber", { number: stepNumber(step.step_seq) })}{isFailedStepStatus(step.status) ? <span className="records-step-failed">{t(`personal.stepPhase.${step.status === "error" ? "error" : "failed"}`)}</span> : null}</>}
      detail={<span className={step.agent_summary == null ? "run-step-unsummarized" : undefined}>{step.agent_summary ?? t("personal.noAgentSummary")}</span>}
      meta={<>{formatClockInstant(step.admitted_at)}{step.status === "active" ? <> · <RunningDuration startedAt={step.inference_started_at ?? step.admitted_at} observedAt={observedAt} receivedAt={receivedAt} /></> : duration === null ? null : <> · {formatMeasuredWallTime(duration)}</>}</>}
    />;
  })}</RowList>;
}

export function WorkExecution({ detail, receivedAt, steps, stepPaging, namespace, onOpenStep, showTitle = true }: {
  detail: DashboardRunDetailViewOutput;
  receivedAt: number;
  steps: readonly DashboardRunStepView[];
  stepPaging?: ReactNode;
  namespace: ReactNode;
  onOpenStep: (stepId: string) => void;
  showTitle?: boolean;
}) {
  const run = detail.run;
  const input = steps.reduce((sum, step) => sum + (step.input_tokens ?? 0), 0);
  const output = steps.reduce((sum, step) => sum + (step.output_tokens ?? 0), 0);
  const meta = [
    t("personal.runStartedAt", { at: formatAbsoluteInstant(run.started_at ?? run.admitted_at) }),
    ...(input === 0 && output === 0 ? [] : [t("personal.runTokensSummed", { input: formatTokenCount(input), output: formatTokenCount(output), count: steps.length })]),
  ];
  const naming = detail.naming_usage;
  return <Grid as="article" columns="single" gap="page" className="subject-page subject-sections work-run">
    <PageHeader title={showTitle ? interactionTitle(run.name) : null} status={runStatus(run, Math.max(detail.step_count, steps.length))} metadata={meta} statusInMetadata />
    {run.trigger_excerpt == null || run.trigger_excerpt === run.name ? null : <Text as="p" role="supporting">{t("personal.executionTrigger", { excerpt: run.trigger_excerpt })}</Text>}
    <ProductSection title={t("personal.executionSteps")}><RunStepRows observedAt={detail.observed_at} receivedAt={receivedAt} steps={steps} onOpenStep={onOpenStep} />{stepPaging}</ProductSection>
    <Grid columns="single" gap="normal">
      {namespace}
      {naming == null ? null : <Text as="p" role="metadata">{t("personal.executionNamingUsage", { model: naming.model_id, input: formatTokenCount(naming.input_tokens ?? 0), output: formatTokenCount(naming.output_tokens ?? 0) })}</Text>}
    </Grid>
  </Grid>;
}
