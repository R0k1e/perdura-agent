import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import type {
  DashboardRunStepDetailView,
  DashboardRunStepView,
  DashboardStepFullContextViewOutput,
} from "@/generated/ui/schemas";
import { useState, type ReactNode } from "react";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { RecordedOutput, RecordedOutputTone } from "@/primitives/RecordedOutput";
import { RecordedValue } from "@/primitives/RecordedValue";
import {
  providerMessageBlockField,
  providerMessageCharacterCount,
  providerMessageMediaBlockCount,
  ProviderMessageCallsView,
  ProviderMessageContentView,
} from "@/primitives/ProviderMessageContent";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { stepNumber } from "@/infra/stepNumber";
import { stepContextUnavailableReason } from "./DataPlaneEntry";
import { formatMeasuredWallTime, formatTime, formatTokenCount, operationOutcomeLabel } from "./format";
import { parseRecordedJson, toToolCallInvocations, type ToolCallInvocationViewModel } from "./recordedStepModels";
import { assembledProseCharacters, assembledProseSections, StepAssembledSections } from "./StepAssembledSections";
import { StepDetailMailbox } from "./StepDetailMailbox";
import { StepDetailIdentity, StepDetailSummary, StepRunMetadata } from "./StepDetailSummary";
import { stateFormLabel } from "./StepObservationSection";
import { StepStateHeld } from "./StepStateHeld";

// The three reads of one recorded snapshot this pane renders, and the copy each
// states its own four states in. One table rather than a branch per state:
// every reader of the snapshot answers the same four questions and only the
// subject's name differs.
type ExactContextTarget = "mailbox" | "assembledContext" | "fullContext";

const EXACT_CONTEXT_COPY: Readonly<Record<ExactContextTarget, Readonly<{ loading: TranslationKey; loadFailed: TranslationKey; unavailable: TranslationKey; empty: TranslationKey }>>> = {
  mailbox: {
    loading: "workbench.stepDetailInspector.loadingMailbox",
    loadFailed: "workbench.stepDetailInspector.mailboxLoadFailed",
    unavailable: "workbench.stepDetailInspector.mailboxUnavailable",
    empty: "workbench.stepDetailInspector.mailboxEmpty",
  },
  assembledContext: {
    loading: "workbench.stepDetailInspector.loadingAssembly",
    loadFailed: "workbench.stepDetailInspector.assemblyLoadFailed",
    unavailable: "workbench.stepDetailInspector.assemblyUnavailable",
    empty: "workbench.stepDetailInspector.assemblyEmpty",
  },
  fullContext: {
    loading: "workbench.stepDetailInspector.loadingFullContext",
    loadFailed: "workbench.stepDetailInspector.fullContextLoadFailed",
    unavailable: "workbench.stepDetailInspector.fullContextUnavailable",
    empty: "workbench.stepDetailInspector.fullContextEmpty",
  },
};

function ExactContextState({ error, loading, unavailableReason, empty, target }: {
  error: boolean;
  loading: boolean;
  unavailableReason: string | null;
  empty: boolean;
  target: ExactContextTarget;
}) {
  const copy = EXACT_CONTEXT_COPY[target];
  if (loading) return <LoadingIndicator label={t(copy.loading)} layout="block" />;
  if (error) return <Text as="p" role="supporting" className="step-empty is-error">{t(copy.loadFailed)}</Text>;
  if (unavailableReason !== null) {
    return <Text as="p" role="supporting" className="step-empty">{t(copy.unavailable, { reason: stepContextUnavailableReason(unavailableReason) })}</Text>;
  }
  return empty ? <Text as="p" role="supporting" className="step-empty">{t(copy.empty)}</Text> : null;
}

type AsyncResult = NonNullable<DashboardRunStepView["unattributed_async_results"]>[number];

/**
 * A syscall this Step raised that had not settled when the Step ended. `outcome`
 * absent means it still has not: "no answer yet" and "answered with nothing" are
 * different facts.
 */
function AsyncResultRow({ result, showTool }: { result: AsyncResult; showTool: boolean }) {
  const outcome = result.outcome ?? null;
  return (
    <Grid columns="implicit" gap="tight" className="step-async-result">
      <Cluster wrap="nowrap" align="baseline" gap="tight" className="perdura-text-metadata step-async-result-head">
        {showTool ? <span className="step-async-result-tool">{result.tool_name}</span> : null}
        <span className={`step-async-result-outcome is-${outcome ?? "pending"}`}>
          {outcome === null ? t("workbench.stepDetailInspector.asyncResultPendingLabel") : operationOutcomeLabel(outcome)}
        </span>
        {result.settled_at === null || result.settled_at === undefined ? null : <time className="step-async-result-time">{formatTime(result.settled_at)}</time>}
      </Cluster>
      {result.excerpt === null || result.excerpt === undefined ? null : <RecordedOutput className="perdura-text-supporting step-async-result-excerpt" text={result.excerpt} />}
    </Grid>
  );
}

/**
 * One recorded payload, read rather than transported. The projection bounds
 * these server-side, so a truncated excerpt is not parseable JSON: the parse is
 * attempted once, formatted on success, and otherwise the excerpt renders
 * exactly as recorded.
 */
function ToolCallPayload({ excerpt }: { excerpt: string }) {
  const parsed = parseRecordedJson(excerpt);
  return parsed === undefined ? <RecordedOutput className="step-tool-call-raw-excerpt" text={excerpt} /> : <RecordedValue value={parsed} />;
}

/**
 * One call as a card: its name, how it ended, its line and duration, and the
 * excerpts it was called with and answered. Pressing the card opens the
 * excerpts as the values they carry and locates its line in the code.
 */
function ToolCallCard({ call, selected, onLocate }: {
  call: ToolCallInvocationViewModel;
  selected: boolean;
  onLocate: (line: number) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const sourceLine = call.sourceLine;
  const content = (
    <>
      <Cluster as="span" wrap="nowrap" align="baseline" gap="normal" className="step-tool-card-head">
        <span className="step-tool-call-name">{call.name}</span>
        <Text role="tag" weight="regular" className={`step-tool-call-outcome is-${call.status === "succeeded" ? "succeeded" : "failed"}`}>{operationOutcomeLabel(call.status)}</Text>
        {call.outcomeUnknown ? <Text role="tag" weight="regular" className="step-tool-call-outcome is-unknown">{t("workbench.stepDetailInspector.outcomeUnknownLabel")}</Text> : null}
        <Inline as="span" gap="tight" className="step-tool-card-meta">
          {sourceLine === null ? null : <span className="step-tool-call-line">{t("workbench.stepDetailInspector.sourceLineTemplate", { line: sourceLine })}</span>}
          <span className="step-tool-call-duration">{formatMeasuredWallTime(call.durationMs)}</span>
        </Inline>
      </Cluster>
      <Grid as="span" columns="implicit" gap="tight-normal" className="step-tool-card-excerpts">
        <span>{t("workbench.stepDetailInspector.toolCallArgsLabel")}</span>
        {expanded ? <ToolCallPayload excerpt={call.argsExcerpt} /> : <code>{call.argsExcerpt}</code>}
        <span>{t("workbench.stepDetailInspector.toolCallResultLabel")}</span>
        {expanded ? <ToolCallPayload excerpt={call.resultExcerpt} /> : <code>{call.resultExcerpt}</code>}
      </Grid>
    </>
  );
  return (
    <Grid columns="implicit" className={`step-tool-card${selected ? " is-selected" : ""}`} data-invocation={call.invocationKey}>
      <Grid as="button" columns="implicit" gap="tight"
        aria-expanded={expanded}
        aria-pressed={sourceLine === null ? undefined : selected}
        className="step-tool-card-main"
        onClick={() => {
          setExpanded((value) => !value);
          if (sourceLine !== null) onLocate(sourceLine);
        }}
        type="button"
      >
        {content}
      </Grid>
      {call.errorSummary === null && call.asyncResults.length === 0 ? null : (
        <Grid columns="single" gap="tight" className="step-tool-card-more">
          {call.errorSummary === null ? null : <RecordedOutput className="step-tool-call-error" text={call.errorSummary} tone={RecordedOutputTone.Error} />}
          {call.asyncResults.length === 0 ? null : (
            <Grid columns="implicit" gap="tight" className="step-async-result-list">
              <Text role="metadata" weight="regular" className="step-block-label">{t("workbench.stepDetailInspector.toolCallAsyncResultLabel")}</Text>
              {call.asyncResults.map((result) => <AsyncResultRow key={result.operation_id} result={result} showTool={false} />)}
            </Grid>
          )}
        </Grid>
      )}
    </Grid>
  );
}

/**
 * The compactable prefix a Compression Step already replaced with one
 * range-anchored index. The exact code stays canonical Message history, so this
 * names the callable that retrieves it rather than text this snapshot lacks.
 */
function CodeHistoryCompacted({ endStepIndex }: { endStepIndex: number }) {
  return (
    <Grid columns="single" gap="tight" className="step-code-history-compacted">
      <p>{t("workbench.dataPlane.codeHistoryCompactedRangeTemplate", { end: stepNumber(endStepIndex) })}</p>
      <Text as="p" role="supporting" className="step-code-history-compacted-hint">{t("workbench.dataPlane.codeHistoryCompactedHintTemplate")}</Text>
    </Grid>
  );
}

function FullContextMessages({ messages }: { messages: DashboardStepFullContextViewOutput["full_context"] }) {
  return (
    <Grid columns="single" gap="0" className="step-context-list">
      {messages.map((message, index) => (
        <section className="step-context-group step-exact-context-message" key={`${message.role}:${index}`}>
          <Row align="baseline" gap="tight-normal" className="perdura-text-metadata step-exact-context-message__labels">
            <code>{message.role}</code>
            {message.tool_call_id ? <code>{message.tool_call_id}</code> : null}
            <span className="step-exact-context-message__chars">
              {providerMessageCharacterCount(message.content)} {t("workbench.stepDetailInspector.charactersUnit")}
              {providerMessageMediaBlockCount(message.content) > 0
                ? ` ${t("workbench.stepDetailInspector.mediaBlockCountTemplate", { count: providerMessageMediaBlockCount(message.content) })}`
                : null}
            </span>
          </Row>
          <ProviderMessageContentView
            className="task-context-lines"
            content={message.content}
            renderMediaBlock={(block, blockIndex) => (
              <p className="step-exact-context-message__media" key={blockIndex}>
                {t("workbench.stepDetailInspector.mediaBlockLabel", { mediaType: providerMessageBlockField(block, "media_type"), path: providerMessageBlockField(block, "path") })}
              </p>
            )}
          />
          <ProviderMessageCallsView
            calls={message.tool_calls}
            className="task-context-lines"
            renderLabel={(call) => <p className="step-exact-context-message__call">{t("workbench.stepDetailInspector.callLabel", { name: call.name, callId: call.call_id })}</p>}
          />
        </section>
      ))}
    </Grid>
  );
}


/**
 * Every section the model was sent, with its size, and how this Step's state
 * section was written when it was a full statement rather than its changes.
 */
function SectionSizes({ context }: { context: DashboardStepFullContextViewOutput }) {
  const sections = context.data_plane_sections ?? [];
  const fullState = context.state_form === "full" ? stateFormLabel(context) : null;
  if (sections.length === 0 && fullState === null) return null;
  return (
    <Grid columns="single" gap="0" className="step-context-sizes">
      {sections.map((section, index) => (
        <Row gap="normal" className="step-context-size" key={`${section.kind}:${index}`}>
          <span>{section.title}</span>
          <span>{t("workbench.dataPlane.charactersTemplate", { count: section.body.length })}</span>
        </Row>
      ))}
      {fullState === null ? null : <Text as="p" role="metadata" className="step-context-state-form">{fullState}</Text>}
    </Grid>
  );
}

function fullContextSummary(step: DashboardRunStepView | null): string | null {
  const input = step?.input_tokens ?? 0;
  const cached = step?.cached_input_tokens ?? 0;
  if (input === 0) return null;
  return cached === 0
    ? t("workbench.stepDialog.fullContextTokens", { tokens: formatTokenCount(input) })
    : t("workbench.stepDialog.fullContextTokensCached", { tokens: formatTokenCount(input), cached: formatTokenCount(cached) });
}

/**
 * Run details of one Step: how it ran, what it received, what its code called
 * and what it held, then, collapsed, the files it touched, everything the
 * model was sent and the identifiers that name it. Nothing is fetched beyond
 * the one snapshot already read.
 */
export function StepDetailRecords({ step, detail, exactContext, contextLoading, contextError, recordedFileTouches, runName, locatedLine, onLocateLine, onOpenHandle, onOpenVariable }: {
  step: DashboardRunStepView | null;
  detail: DashboardRunStepDetailView | null;
  exactContext: DashboardStepFullContextViewOutput | null;
  contextLoading: boolean;
  contextError: boolean;
  recordedFileTouches: ReactNode;
  runName: string | null;
  locatedLine: number | null;
  onLocateLine: (line: number) => void;
  onOpenHandle?: (publicPath: string) => void;
  onOpenVariable?: (publicPath: string) => void;
}) {
  const unavailableReason = exactContext?.availability === "unavailable" ? (exactContext.unavailable_reason ?? "unknown") : null;
  const available = exactContext?.availability === "available";
  const mailboxItems = exactContext?.mailbox_items ?? null;
  const recordedSections = exactContext?.data_plane_sections ?? null;
  const assembledSections = recordedSections === null ? null : assembledProseSections(recordedSections);
  const toolCalls = toToolCallInvocations(step?.tool_calls);
  const unattributed = step?.unattributed_async_results ?? [];
  const contextSize = fullContextSummary(step);

  // The one word the whole snapshot read is in, before any one subject counts
  // what it holds. Null means each subject may state its own size.
  function snapshotStateWord(): string | null {
    if (contextLoading) return t("workbench.stepDetailInspector.loadingLabel");
    if (contextError) return t("workbench.stepDetailInspector.errorLabel");
    if (exactContext?.availability === "unavailable") return t("workbench.stepDetailInspector.unavailableLabel");
    return available ? null : t("workbench.stepDetailInspector.loadingLabel");
  }

  function mailboxSummary(): string {
    const state = snapshotStateWord();
    if (state !== null) return state;
    if (mailboxItems === null) return t("workbench.stepDetailInspector.unavailableLabel");
    return mailboxItems.length === 0 ? t("workbench.stepDetailInspector.noDataLabel") : t("workbench.stepDetailInspector.mailboxItemCount", { count: mailboxItems.length });
  }

  function assemblySummary(): string {
    const state = snapshotStateWord();
    if (state !== null) return state;
    if (assembledSections === null) return t("workbench.stepDetailInspector.unavailableLabel");
    return assembledSections.length === 0
      ? t("workbench.stepDetailInspector.noDataLabel")
      : t("workbench.stepDetailInspector.assemblyMetaTemplate", { sections: assembledSections.length, characters: assembledProseCharacters(assembledSections) });
  }

  return (
    <div className="step-records">
      {step === null ? null : <StepRunMetadata exactContext={exactContext} runName={runName} step={step} />}
      <StepDetailMailbox
        available={available}
        items={mailboxItems}
        state={<ExactContextState empty={available && mailboxItems !== null && mailboxItems.length === 0} error={contextError} loading={contextLoading} target="mailbox" unavailableReason={unavailableReason} />}
        summary={mailboxSummary()}
      />
      {toolCalls.length === 0 && unattributed.length === 0 ? null : (
        <Grid as="section" columns="single" gap="tight" className="step-run-section step-tool-calls">
          <Row as="h3" gap="normal" className="perdura-text-label perdura-text-semibold step-run-heading">
            {t("workbench.stepDetailInspector.toolCallsSubheading")}
            <small>{t("workbench.stepDetailInspector.toolUseCountTemplate", { count: step?.tool_calls?.length ?? 0 })}{toolCalls.some((call) => call.sourceLine !== null) ? ` · ${t("workbench.stepDialog.toolCallsLocate")}` : null}</small>
          </Row>
          <Grid columns="implicit" gap="tight" className="step-tool-call-list">
            {toolCalls.map((call) => <ToolCallCard call={call} key={call.invocationKey} onLocate={onLocateLine} selected={call.sourceLine !== null && call.sourceLine === locatedLine} />)}
            {unattributed.length === 0 ? null : (
              <Grid columns="implicit" gap="tight" className="step-async-result-list">
                <Text role="metadata" weight="regular" className="step-block-label">{t("workbench.stepDetailInspector.unattributedAsyncResultsLabel")}</Text>
                {unattributed.map((result) => <AsyncResultRow key={result.operation_id} result={result} showTool />)}
              </Grid>
            )}
          </Grid>
        </Grid>
      )}
      <StepStateHeld
        context={exactContext}
        onOpenHandle={onOpenHandle}
        onOpenVariable={onOpenVariable}
        state={available ? null : <ExactContextState empty={false} error={contextError} loading={contextLoading} target="assembledContext" unavailableReason={unavailableReason} />}
      />
      <div className="step-records-collapsed">
        {recordedFileTouches}
        <DisclosurePanel
          className="step-full-context-card"
          summary={<><Text role="metadata" weight="regular" className="step-block-label">{t("workbench.stepDetailInspector.fullContextHeading")}</Text>{contextSize === null ? null : <Text role="metadata" className="step-block-count">{contextSize}</Text>}</>}
        >
          {exactContext === null ? null : <SectionSizes context={exactContext} />}
          <StepDetailSummary detail={detail} exactContext={exactContext} />
          {exactContext?.code_history_compacted_until_step_seq === null || exactContext?.code_history_compacted_until_step_seq === undefined ? null : <CodeHistoryCompacted endStepIndex={exactContext.code_history_compacted_until_step_seq} />}
          <StepAssembledSections
            capabilityInstruction={exactContext?.capability_instruction ?? null}
            capabilities={exactContext?.capabilities ?? null}
            sections={assembledSections}
            state={<ExactContextState empty={available && assembledSections !== null && assembledSections.length === 0 && (exactContext?.capabilities?.length ?? 0) === 0} error={contextError} loading={contextLoading} target="assembledContext" unavailableReason={unavailableReason} />}
            structuredUnavailable={available && assembledSections === null}
            summary={assemblySummary()}
          />
          <DisclosurePanel className="step-raw-context" summary={<Text role="metadata" weight="regular" className="step-block-label">{t("workbench.stepDialog.rawTextLabel")}</Text>}>
            <ExactContextState empty={available && exactContext?.full_context.length === 0} error={contextError} loading={contextLoading} target="fullContext" unavailableReason={unavailableReason} />
            {available && exactContext !== null && exactContext.full_context.length > 0 ? <FullContextMessages messages={exactContext.full_context} /> : null}
          </DisclosurePanel>
        </DisclosurePanel>
        {step === null ? null : <StepDetailIdentity detail={detail} exactContext={exactContext} step={step} />}
      </div>
    </div>
  );
}
