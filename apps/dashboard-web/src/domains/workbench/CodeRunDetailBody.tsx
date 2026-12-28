import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { CopySimple } from "@phosphor-icons/react";
import { useState, type KeyboardEvent } from "react";
import type {
  DashboardCodeRunDetailViewOutput,
  DashboardNamespaceChangesOutput,
  DashboardCodeRunFilesViewOutput,
  DashboardCodeRunPromptViewOutput,
  DashboardRecordedFileLocationOutput,
  DashboardTextOutputView,
  DashboardWorkItemTransitionView,
} from "@/generated/ui/schemas";
import { codeRunStatus } from "@/domains/personal/pageStatus";
import { RetryableFailure } from "@/domains/personal/ContextQueryView";
import { t } from "@/infra/i18n/t";
import { ModelFailureDetails } from "@/infra/platform/failurePresentation";
import { Button } from "@/primitives/Button";
import { CodeBlock } from "@/primitives/CodeBlock";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { RecordedValue } from "@/primitives/RecordedValue";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { nextTabIndex } from "@/primitives/tabs/keyboard";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { CodeRunDetailRecords } from "./CodeRunDetailRecords";
import { CodeRunFiles } from "./CodeRunFiles";
import { isFailedCodeRun } from "./format";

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

export type CodeRunDetailPaneKey = "output" | "changes" | "records";

const TABS: readonly { key: CodeRunDetailPaneKey; label: () => string }[] = [
  { key: "output", label: () => t("workbench.codeRun.outputTab") },
  { key: "changes", label: () => t("workbench.codeRun.changesTab") },
  { key: "records", label: () => t("workbench.codeRun.recordsTab") },
];

/** The part of one recorded read this surface needs to state its own state. */
export type CodeRunRead<T> = Readonly<{
  data?: T;
  isLoading: boolean;
  isError?: boolean;
  error?: unknown;
  refetch?: () => unknown;
}>;

export function ReadState({ connectionId, read }: { connectionId: string; read: CodeRunRead<unknown> }) {
  if (read.isLoading) return <LoadingIndicator layout="block" label={t("app.router.pendingLabel")} />;
  return read.isError === true ? <RetryableFailure connectionId={connectionId} failure={read.error} onRetry={() => { void read.refetch?.(); }} /> : null;
}

function CodeRunText({ label, output }: { label: string; output: DashboardTextOutputView }) {
  const [expanded, setExpanded] = useState(false);
  const { copied, copy } = useCopyToClipboard();
  const clamps = output.text.length > OUTPUT_CLAMP_CHARACTERS;
  return (
    <section aria-label={label}>
      <h3 className="perdura-text-label perdura-text-semibold code-run-heading">{label}</h3>
      <div className={`code-run-detail-output-text${clamps && !expanded ? " is-clamped" : ""}`}>{output.text}</div>
      <Cluster wrap="nowrap" gap="normal" className="perdura-text-metadata code-run-detail-output-actions">
        {clamps ? <Button variant="link" size="sm" aria-expanded={expanded} onClick={() => setExpanded((value) => !value)}>{expanded ? t("workbench.codeRun.collapse") : t("workbench.codeRun.expand")}</Button> : null}
        {output.omitted_characters === 0 ? null : <span>{output.omitted_characters == null ? t("workbench.codeRun.outputCut") : t("workbench.codeRun.charactersOmitted", { count: output.omitted_characters })}</span>}
        <Button aria-label={t("workbench.codeRun.copyOutput", { label })} className={copied ? "is-copied" : ""} onClick={() => copy(output.text)} variant="icon">
          <CopySimple size={15} />
        </Button>
      </Cluster>
    </section>
  );
}

function CodeRunErrorLocation({ detail }: { detail: DashboardCodeRunDetailViewOutput }) {
  const location = detail.error?.location;
  return location == null ? null : <small>{location}</small>;
}

/** How this CodeRun ended, stated first in the Output pane when it did not simply finish. */
function CodeRunOutcome({ detail }: { detail: DashboardCodeRunDetailViewOutput }) {
  const { status, started_at: startedAt } = detail.code_run;
  if (isFailedCodeRun(status)) {
    const { word, reason } = codeRunStatus(detail);
    return (
      <Grid columns="implicit" gap="tight" className="code-run-detail-failure" role="alert">
        <strong>{word}</strong>
        {reason}
        <CodeRunErrorLocation detail={detail} />
        {detail.error?.model_failure == null ? null : <ModelFailureDetails failure={detail.error.model_failure} />}
      </Grid>
    );
  }
  if (status === "interrupted") {
    const cause = detail.error?.summary;
    return (
      <>
        <Text as="p" role="supporting">{t(startedAt === null ? "workbench.codeRun.interruptedBeforeCode" : "workbench.codeRun.interruptedWhileRunning")}</Text>
        {cause == null || cause === "" || cause === status ? null : <Text as="p" role="supporting">{t("workbench.codeRun.interruptedCause", { cause })}</Text>}
        <CodeRunErrorLocation detail={detail} />
      </>
    );
  }
  if (status === "needs_decision") return <Text as="p" role="supporting">{detail.decision_reason == null ? t("workbench.codeRun.needsDecision") : t("workbench.codeRun.needsDecisionReason", { reason: detail.decision_reason })}</Text>;
  return null;
}

function CodeRunStopPoint({ detail }: { detail: DashboardCodeRunDetailViewOutput }) {
  const stop = detail.stopped_at;
  if (stop == null || detail.code_run.status !== "running") return null;
  const line = stop.line == null ? null : t("workbench.codeRun.atLine", { line: stop.line });
  const waiting = stop.waiting_for == null ? null : t("workbench.codeRun.waitingFor", { subject: stop.waiting_for });
  return <Text as="p" role="supporting">{[line, waiting ?? stop.text].filter((part) => part != null).join(" · ")}</Text>;
}

function CodeRunOutputPane({ detail }: { detail: DashboardCodeRunDetailViewOutput }) {
  const unsettled = detail.code_run.settled_at === null;
  const outputs = [
    { label: t("workbench.codeRun.value"), output: detail.value == null ? null : { text: detail.value, omitted_characters: 0 } },
    { label: t("workbench.codeRun.stdout"), output: detail.stdout ?? null },
    { label: t("workbench.codeRun.stderr"), output: detail.stderr ?? null },
  ].flatMap(({ label, output }) => output === null || output.text === "" ? [] : [{ label, output }]);
  return (
    <Grid as="section" columns="single" gap="normal">
      <CodeRunOutcome detail={detail} />
      <CodeRunStopPoint detail={detail} />
      {outputs.map(({ label, output }) => <CodeRunText key={label} label={label} output={output} />)}
      {outputs.length > 0 ? null : <Text as="p" role="supporting">{t(unsettled ? "workbench.codeRun.outputNotYet" : "workbench.codeRun.noOutput")}</Text>}
      {detail.finish_reason == null || !CUT_SHORT_FINISH_REASONS.has(detail.finish_reason.toLowerCase()) ? null : (
        <p className="code-run-finish-reason">{t("workbench.codeRun.cutShort", { reason: detail.finish_reason })}</p>
      )}
    </Grid>
  );
}

function NamespaceChanges({ changes }: { changes: DashboardNamespaceChangesOutput }) {
  const { variables, handles, omitted } = changes;
  if (variables.length + handles.length + omitted === 0) return null;
  return <section className="namespace">
    {variables.length === 0 ? null : <h3 className="code-run-heading">{t("workbench.namespace.variables")}</h3>}
    {variables.map((item) => <Grid columns="single" gap="tight" className="namespace-entry" key={item.name}>
      <Text role="metadata">{t(`workbench.codeRun.change.${item.kind}`)} · {item.type_label}</Text>
      <code title={item.name} className="namespace-variable-preview">{item.name}</code>
      <code title={[item.previous, item.current].filter(value => value !== null).join(" → ")} className="namespace-variable-preview">{item.previous}{item.previous !== null && item.current !== null ? " → " : ""}{item.current}</code>
    </Grid>)}
    {handles.length === 0 ? null : <h3 className="code-run-heading">{t("workbench.codeRun.handles")}</h3>}
    {handles.map((item) => <DisclosurePanel className="namespace-entry" key={item.name} summary={
      <Grid columns="single" gap="tight">
        <Text role="metadata">{t(`workbench.codeRun.change.${item.kind}`)} · {item.type_label}</Text>
        <code title={item.name} className="namespace-variable-preview">{item.name}</code>
      </Grid>
    }>
      {item.previous === null ? null : <RecordedValue value={item.previous} />}
      {item.current === null ? null : <RecordedValue value={item.current} />}
    </DisclosurePanel>)}
    {omitted === 0 ? null : <Text role="metadata">{t("workbench.codeRun.omittedChanges", { count: omitted })}</Text>}
  </section>;
}

function WorkTransitions({ transitions, goal, onOpen }: { transitions: readonly DashboardWorkItemTransitionView[]; goal: (workItemId: string) => string | null; onOpen: (workItemId: string) => void }) {
  if (transitions.length === 0) return null;
  return (
    <section>
      <h3 className="perdura-text-label perdura-text-semibold code-run-heading">{t("workbench.codeRun.workItems")}</h3>
      {transitions.map((item, index) => (
        <Row align="baseline" gap="normal" className="code-run-transition" key={`${item.work_item_id}:${index}`}>
          <Text role="metadata">{t(`personal.workTransition.${item.transition}`)}</Text>
          <Button variant="link" onClick={() => onOpen(item.work_item_id)}>{goal(item.work_item_id) ?? t("workbench.codeRun.workItemFallback")}</Button>
        </Row>
      ))}
    </section>
  );
}

/**
 * The one renderer of a CodeRun: its code on the left and, on the right, what
 * it produced, what it changed and how it ran, one tab at a time. An Operation
 * in Run details locates its line in the code beside it.
 */
export function CodeRunDetailBody({ connectionId, detailQuery, filesQuery, promptQuery, promptRequested, onRequestPrompt, inferenceName, onOpenInference, pane, onPaneChange, workItemGoal, onOpenWorkItem, onOpenFile }: {
  connectionId: string;
  detailQuery: CodeRunRead<DashboardCodeRunDetailViewOutput>;
  filesQuery: CodeRunRead<DashboardCodeRunFilesViewOutput>;
  promptQuery: CodeRunRead<DashboardCodeRunPromptViewOutput>;
  promptRequested: boolean;
  onRequestPrompt: () => void;
  inferenceName: string | null;
  onOpenInference: (inferenceId: string) => void;
  pane: CodeRunDetailPaneKey;
  onPaneChange: (pane: CodeRunDetailPaneKey) => void;
  workItemGoal: (workItemId: string) => string | null;
  onOpenWorkItem: (workItemId: string) => void;
  onOpenFile: (location: DashboardRecordedFileLocationOutput) => void;
}) {
  const [locatedLine, setLocatedLine] = useState<number | null>(null);
  const detail = detailQuery.data ?? null;
  const files = filesQuery.data;
  const transitions = detail?.code_run.work_item_transitions ?? [];
  const unsettled = detail !== null && detail.code_run.settled_at === null;
  const changes = detail?.namespace_changes;
  const count = transitions.length + (changes == null ? 0 : changes.variables.length + changes.handles.length + changes.omitted);
  const variablesMissing = changes == null && !unsettled && detail?.code_run.started_at != null;
  const nothingChanged = !variablesMissing && count === 0 && files !== undefined && files.touched_file_count === 0 && files.changes.length === 0;

  function moveTab(event: KeyboardEvent<HTMLDivElement>) {
    const index = nextTabIndex(event.key, TABS.findIndex((tab) => tab.key === pane), TABS.length, "horizontal");
    const next = index === null ? undefined : TABS[index];
    if (next === undefined) return;
    event.preventDefault();
    onPaneChange(next.key);
    event.currentTarget.querySelector<HTMLElement>(`[data-code-run-tab="${next.key}"]`)?.focus();
  }

  return (
    <SplitSurface className="code-run-detail" layout="document" data-pane={pane}>
      <SplitSurfacePane label={t("workbench.codeRun.code")} kind="rail" className="code-run-detail-code">
        <ReadState connectionId={connectionId} read={detailQuery} />
        {detail === null ? null : detail.code === null
          ? <Text as="p" role="supporting">{t(unsettled ? "workbench.codeRun.codeNotYet" : "workbench.codeRun.noCode")}</Text>
          : <CodeBlock wrapToggle code={detail.code} executedLineCount={detail.error?.executed_line_count ?? null} highlightedLine={locatedLine} language="python" lineNumbers />}
      </SplitSurfacePane>
      <SplitSurfacePane kind="detail" className="code-run-detail-side" flow="stack">
        <Row gap="loose" aria-label={t("workbench.codeRun.tabsLabel")} className="code-run-detail-tabs" onKeyDown={moveTab} role="tablist">
          {TABS.map((tab) => (
            <button aria-selected={pane === tab.key} data-code-run-tab={tab.key} key={tab.key} onClick={() => onPaneChange(tab.key)} role="tab" tabIndex={pane === tab.key ? 0 : -1} type="button">
              {tab.label()}
              {tab.key !== "changes" || count === 0 ? null : <small>{count}</small>}
            </button>
          ))}
        </Row>
        <div aria-label={TABS.find((tab) => tab.key === pane)?.label()} className="code-run-detail-pane" role="tabpanel">
          {detail === null ? (detailQuery.isLoading ? <ReadState connectionId={connectionId} read={detailQuery} /> : null) : pane === "output" ? <CodeRunOutputPane detail={detail} /> : pane === "changes" ? (
            <Grid as="section" columns="single" gap="normal">
              {variablesMissing ? <Text as="p" role="supporting">{t("workbench.namespace.notKept")}</Text> : null}
              {changes == null ? null : <NamespaceChanges changes={changes} />}
              <WorkTransitions goal={workItemGoal} onOpen={onOpenWorkItem} transitions={transitions} />
              <ReadState connectionId={connectionId} read={filesQuery} />
              {files === undefined ? null : <CodeRunFiles files={files} onOpenFile={onOpenFile} />}
              {nothingChanged ? <Text as="p" role="supporting">{t(unsettled ? "workbench.codeRun.changesNotYet" : "workbench.codeRun.noChanges")}</Text> : null}
            </Grid>
          ) : (
            <CodeRunDetailRecords
              connectionId={connectionId}
              codeRun={detail.code_run}
              inferenceName={inferenceName}
              onOpenInference={onOpenInference}
              locatedLine={locatedLine}
              onLocateLine={(line) => setLocatedLine((current) => (current === line ? null : line))}
              onRequestPrompt={onRequestPrompt}
              promptQuery={promptQuery}
              promptRequested={promptRequested}
            />
          )}
        </div>
      </SplitSurfacePane>
    </SplitSurface>
  );
}
