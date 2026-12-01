import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { CopySimple } from "@phosphor-icons/react";
import { useMemo, useState, type KeyboardEvent, type ReactNode } from "react";
import type {
  DashboardRunStepDetailView,
  DashboardRunStepView,
  DashboardStepFullContextViewOutput,
  DashboardStepTextOutputView,
} from "@/generated/ui/schemas";
import { RecordedFailure, stepStatus } from "@/domains/personal/pageStatus";
import { RetryableFailure } from "@/domains/personal/ContextQueryView";
import { t } from "@/infra/i18n/t";
import { ModelFailureDetails } from "@/infra/platform/failurePresentation";
import { Button } from "@/primitives/Button";
import { CodeBlock } from "@/primitives/CodeBlock";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { nextTabIndex } from "@/primitives/tabs/keyboard";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import type { WorkItemPresentation } from "./DataPlaneEntry";
import { isFailedStepStatus, stepStatusLabel } from "./format";
import { StepDetailChanges } from "./StepDetailChanges";
import { StepDetailRecords } from "./StepDetailRecords";
import { recordedWorkItemGoals, stepChanges } from "./stepDetailModel";

// Finish reasons that mean the response was cut off: a length cap in any
// provider vocabulary, a content filter, or an unfinished answer. Every other
// reason, including a stop to call tools, is a normal completion.
const CUT_SHORT_FINISH_REASONS: ReadonlySet<string> = new Set([
  "length",
  "max_tokens",
  "model_context_window_exceeded",
  "content_filter",
  "incomplete",
]);

// Past this much text the output clamps and offers to expand.
const OUTPUT_CLAMP_CHARACTERS = 300;

export type StepDetailPaneKey = "output" | "changes" | "records";

const STEP_TABS: readonly { key: StepDetailPaneKey; label: () => string }[] = [
  { key: "output", label: () => t("workbench.stepDialog.outputHeading") },
  { key: "changes", label: () => t("workbench.stepDialog.variablesHeading") },
  { key: "records", label: () => t("workbench.stepDialog.runDetails") },
];

/** The part of one recorded read this surface needs to state its own state. */
export type StepRead<T> = Readonly<{
  data?: T;
  isLoading: boolean;
  isError?: boolean;
  error?: unknown;
  refetch?: () => unknown;
}>;

function ReadFailure({ connectionId, read }: { connectionId: string; read: StepRead<unknown> }) {
  return read.isError === true ? <RetryableFailure connectionId={connectionId} failure={read.error} onRetry={() => { void read.refetch?.(); }} /> : null;
}

function Pending() {
  return <LoadingIndicator layout="block" label={t("app.router.pendingLabel")} />;
}

function StepOutput({ output }: { output: DashboardStepTextOutputView }) {
  const [expanded, setExpanded] = useState(false);
  const { copied, copy } = useCopyToClipboard();
  const clamps = output.text.length > OUTPUT_CLAMP_CHARACTERS;
  return (
    <>
      <div className={`step-detail-output-text${clamps && !expanded ? " is-clamped" : ""}`}>{output.text}</div>
      <Cluster wrap="nowrap" gap="normal" className="perdura-text-metadata step-detail-output-actions">
        {clamps ? <Button className="step-detail-more" variant="link" size="sm" aria-expanded={expanded} onClick={() => setExpanded((value) => !value)}>{expanded ? t("workbench.stepDialog.collapse") : t("workbench.stepDialog.expand")}</Button> : null}
        {output.omitted_characters > 0 ? <span className="step-detail-output-omitted">{t("workbench.stepDetailInspector.charactersOmittedTemplate", { count: output.omitted_characters })}</span> : null}
        <Button aria-label={t("workbench.stepDetailInspector.copyProgramOutput")} className={copied ? "is-copied" : ""} onClick={() => copy(output.text)} variant="icon">
          <CopySimple size={15} />
        </Button>
      </Cluster>
    </>
  );
}

/**
 * How this Step ended, first in the Output pane when it did not simply finish:
 * a return not taken is a plain note, any other failure states its reason and
 * its line is marked in the code.
 */
function StepOutcome({ step, detail }: { step: DashboardRunStepView | null; detail: DashboardRunStepDetailView | null }) {
  if (detail?.status === "partial" || (detail === null && step?.status === "partial")) {
    const lineCount = detail?.terminal_error?.executed_line_count ?? null;
    return (
      <Text as="p" role="supporting" className="step-detail-note">
        {lineCount === null ? t("workbench.stepDialog.returnNotTakenAnyLine") : t("workbench.stepDialog.returnNotTaken", { line: lineCount + 1 })}
      </Text>
    );
  }
  if (detail?.status === "interrupted" || (detail === null && step?.status === "interrupted")) {
    return <Text as="p" role="supporting" className="step-detail-note">{t("workbench.stepDialog.interruptedBeforeCode")}</Text>;
  }
  const failedDetail = detail !== null && (detail.terminal_error != null || detail.status === "failed" || detail.status === "error");
  if (!failedDetail && (step === null || !isFailedStepStatus(step.status))) return null;
  const status = failedDetail ? stepStatus(detail) : null;
  const recorded = status?.reason ?? (step?.error == null ? null : <RecordedFailure text={step.error} />);
  return (
    <Grid columns="implicit" gap="tight" className="step-detail-failure" role="alert">
      <strong>{status?.word ?? stepStatusLabel(step?.status ?? "failed")}</strong>
      {recorded}
      {detail?.terminal_error?.model_failure == null ? null : <ModelFailureDetails failure={detail.terminal_error.model_failure} />}
    </Grid>
  );
}

/**
 * The one renderer of a recorded Step: its code on the left and, on the right,
 * what it produced, what it changed and how it ran, one tab at a time. A tool
 * call in Run details locates its line in the code beside it.
 */
export function StepDetailBody({ connectionId, step, detailQuery, exactContextQuery, recordedFileTouches, runName, pane, onPaneChange, onOpenHandle, onOpenVariable, onOpenWorkItem }: {
  connectionId: string;
  step: DashboardRunStepView | null;
  detailQuery: StepRead<DashboardRunStepDetailView>;
  exactContextQuery: StepRead<DashboardStepFullContextViewOutput>;
  recordedFileTouches: ReactNode;
  runName?: string | null;
  pane: StepDetailPaneKey;
  onPaneChange: (pane: StepDetailPaneKey) => void;
  onOpenHandle?: (publicPath: string) => void;
  onOpenVariable?: (publicPath: string) => void;
  onOpenWorkItem?: (workItemId: string) => void;
}) {
  const [locatedLine, setLocatedLine] = useState<number | null>(null);
  const detail = detailQuery.data ?? null;
  const exactContext = exactContextQuery.data ?? null;
  const active = detail?.status === "active" || (detail === null && step?.status === "active");
  const workItems = exactContext?.work_items ?? null;
  // A Work Item is named by its goal, which this Step's own recorded context
  // already carries; the id-derived label survives only for one it never read.
  const workItem: WorkItemPresentation = useMemo(() => {
    const goals = new Map([...recordedWorkItemGoals(exactContext), ...(workItems ?? []).map((item): [string, string] => [item.work_item_id, item.goal])]);
    return { displayName: (workItemId: string) => goals.get(workItemId) ?? t("workbench.taskCanvas.workItemFallback"), onOpen: onOpenWorkItem };
  }, [exactContext, onOpenWorkItem, workItems]);
  const code = detail?.canonical_code ?? null;
  const transitions = step?.work_item_transitions ?? [];
  const changeCount = stepChanges(exactContext, transitions, () => ({ name: "", current: null })).length;
  const counts: Partial<Record<StepDetailPaneKey, number>> = changeCount === 0 || active ? {} : { changes: changeCount };
  // A return not taken ran its block, so no line is drawn as raised or unrun.
  const executedLineCount = detail?.status === "partial" ? null : detail?.terminal_error?.executed_line_count ?? null;

  function moveTab(event: KeyboardEvent<HTMLDivElement>) {
    const index = nextTabIndex(event.key, STEP_TABS.findIndex((tab) => tab.key === pane), STEP_TABS.length, "horizontal");
    const next = index === null ? undefined : STEP_TABS[index];
    if (next === undefined) return;
    event.preventDefault();
    onPaneChange(next.key);
    event.currentTarget.querySelector<HTMLElement>(`[data-step-tab="${next.key}"]`)?.focus();
  }

  return (
    <SplitSurface className="step-detail" layout="document" data-pane={pane}>
      <SplitSurfacePane label={t("workbench.stepDialog.codeHeading")} kind="rail" className="step-detail-code">
        {detailQuery.isLoading ? <Pending /> : <ReadFailure connectionId={connectionId} read={detailQuery} />}
        {code === null ? (
          detailQuery.isLoading || detailQuery.isError === true ? null : <Text as="p" role="supporting" className="step-empty">{t(active ? "workbench.stepDialog.codeNotYet" : "workbench.stepDialog.noCode")}</Text>
        ) : (
          <CodeBlock wrapToggle code={code} executedLineCount={executedLineCount} highlightedLine={locatedLine} language="python" lineNumbers />
        )}
      </SplitSurfacePane>
      <SplitSurfacePane kind="detail" className="step-detail-side" flow="stack">
        <Row gap="loose" aria-label={t("workbench.stepDialog.tabsLabel")} className="step-detail-tabs" onKeyDown={moveTab} role="tablist">
          {STEP_TABS.map((tab) => (
            <button aria-selected={pane === tab.key} data-step-tab={tab.key} key={tab.key} onClick={() => onPaneChange(tab.key)} role="tab" tabIndex={pane === tab.key ? 0 : -1} type="button">
              {tab.label()}
              {counts[tab.key] === undefined ? null : <small>{counts[tab.key]}</small>}
            </button>
          ))}
        </Row>
        <div aria-label={STEP_TABS.find((tab) => tab.key === pane)?.label()} className="step-detail-pane" role="tabpanel">
          {pane === "output" ? (
            <section className="step-detail-output">
              <StepOutcome detail={detail} step={step} />
              {detailQuery.isLoading ? <Pending /> : null}
              {detail?.text_output === null || detail?.text_output === undefined || detail.text_output.text === ""
                ? detailQuery.isLoading || detailQuery.isError === true ? null : <Text as="p" role="supporting" className="step-empty">{t(active ? "workbench.stepDetailInspector.stepExecutionInProgress" : "workbench.stepDialog.noOutput")}</Text>
                : <StepOutput output={detail.text_output} />}
              {detail?.finish_reason === null || detail?.finish_reason === undefined || !CUT_SHORT_FINISH_REASONS.has(detail.finish_reason.toLowerCase()) ? null : (
                <p className="step-finish-reason">{t("workbench.stepDetailInspector.finishReasonCutShortTemplate", { reason: detail.finish_reason })}</p>
              )}
            </section>
          ) : null}
          {pane === "changes" ? (
            <section className="step-detail-changes">
              {exactContextQuery.isLoading ? <Pending /> : <ReadFailure connectionId={connectionId} read={exactContextQuery} />}
              {exactContextQuery.isLoading || exactContextQuery.isError === true ? null : active ? (
                <Text as="p" role="supporting" className="step-empty">{t("workbench.stepDialog.changesNotYet")}</Text>
              ) : (
                <StepDetailChanges context={exactContext} transitions={transitions} workItem={workItem} />
              )}
            </section>
          ) : null}
          {pane === "records" ? (
            <section className="step-detail-records">
              <StepDetailRecords
                contextError={exactContextQuery.isError === true}
                contextLoading={exactContextQuery.isLoading}
                detail={detail}
                exactContext={exactContext}
                locatedLine={locatedLine}
                onLocateLine={(line) => setLocatedLine((current) => (current === line ? null : line))}
                onOpenHandle={onOpenHandle}
                onOpenVariable={onOpenVariable}
                recordedFileTouches={recordedFileTouches}
                runName={runName ?? null}
                step={step}
              />
            </section>
          ) : null}
        </div>
      </SplitSurfacePane>
    </SplitSurface>
  );
}
