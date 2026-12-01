import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import type {
  DashboardStepFullContextView,
  DashboardRunStepDetailView,
  DashboardRunStepView,
} from "@/generated/ui/schemas";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { IdentityChip } from "@/primitives/IdentityChip";
import {
  formatLifecycleTimestamp,
  formatMeasuredWallTime,
  formatTokenCount,
  measuredStepDurationMs,
  stepDotTone,
  stepModeLabel,
  stepStatusLabel,
} from "./format";
import { stepWakeReason } from "./stepDetailModel";
import { t } from "@/infra/i18n/t";
import { StepBlock } from "./StepDetailBlock";
import {
  PromptCompositionBar,
  PromptCompositionDepth,
  type PromptCompositionSegment,
} from "@/primitives/PromptCompositionBar";
import { hint, whenTruncated } from "@/primitives/tooltip";

// `DashboardStepResultStatus.COMPLETED` — the one outcome that needs no word,
// because it is what a Step that ran to the end reports.
const STEP_COMPLETED_STATUS = "completed";

/**
 * What the Step cost, in the unit both sides share. The track is the two token
 * counts against each other; the characters beside them are the other quantity
 * with the other denominator, and the two are never folded.
 *
 * The cache is not on this bar. It covers a leading prefix of the prompt, so
 * what it reaches is a point rather than a slice, and it belongs where the
 * prompt is drawn — on the Task page's shape.
 */
function promptSegments(
  context: DashboardStepFullContextView | null,
  outputCharacters: number | null,
): readonly PromptCompositionSegment[] {
  const composition = context?.prompt_composition ?? null;
  if (composition === null && outputCharacters === null) {
    return [];
  }
  return [
    { key: "static_prompt", label: "Static", characters: composition?.static_prompt.characters ?? 0, characterDelta: null },
    { key: "data_plane", label: "Data Plane", characters: composition?.data_plane.characters ?? 0, characterDelta: null },
    { key: "control_plane", label: "Control Plane", characters: composition?.control_plane.characters ?? 0, characterDelta: null },
    { key: "output", label: "Output", characters: outputCharacters ?? 0, characterDelta: null },
  ];
}

function StepSummaryMetadata({
  context,
  detail,
}: {
  context: DashboardStepFullContextView | null;
  detail: DashboardRunStepDetailView | null;
}) {
  const composition = context?.prompt_composition ?? null;
  const mailboxItems = context?.mailbox_items ?? null;
  const memoryHits = (mailboxItems ?? []).reduce(
    (sum, item) => sum + (item.message.memory?.length ?? 0),
    0,
  );
  const promptCharacters = composition === null
    ? null
    : composition.static_prompt.characters
      + composition.data_plane.characters
      + composition.control_plane.characters;
  const outputCharacters = detail?.text_output?.total_characters ?? null;
  return (
    <Row align="baseline" gap="tight-normal" className="perdura-text-metadata step-summary-metadata">
        {composition?.retained_turns === null || composition?.retained_turns === undefined ? null : (
          <span><b>{composition.retained_turns.length}</b>{t("workbench.stepDetailInspector.retainedTurnsLabel")}</span>
        )}
        {composition?.current_mailbox_characters === null || composition?.current_mailbox_characters === undefined ? null : (
          <span><b>{composition.current_mailbox_characters.toLocaleString()}</b>{t("workbench.stepDetailInspector.mailboxCharactersLabel")}</span>
        )}
        {mailboxItems === null ? null : (
          <span><b>{mailboxItems.length}</b>{t("workbench.stepDetailInspector.mailboxMessagesLabel")}</span>
        )}
        <span><b>{memoryHits}</b>{t("workbench.stepDetailInspector.memoryHitsLabel")}</span>
      {promptCharacters === null && outputCharacters === null ? null : (
        <span>{t("workbench.stepDetailInspector.charactersRatioTemplate", { prompt: promptCharacters ?? 0, output: outputCharacters ?? 0 })}
          {(detail?.text_output?.omitted_characters ?? 0) === 0 ? null : t("workbench.stepDetailInspector.charactersOmittedTemplate", { count: detail?.text_output?.omitted_characters ?? 0 })}
        </span>
      )}
    </Row>
  );
}

/**
 * The shape of what went into the Step and what came out of it: the prompt's
 * composition and the context it carried. The Agent's own sentence and the
 * measured time and tokens are the Step head's.
 */
export function StepDetailSummary({
  detail,
  exactContext,
}: {
  detail: DashboardRunStepDetailView | null;
  exactContext: DashboardStepFullContextView | null;
}) {
  const outputCharacters = detail?.text_output?.total_characters ?? null;
  const segments = promptSegments(exactContext, outputCharacters);
  return (
    <StepBlock
      className="step-primary-summary"
      label={t("workbench.stepDetailInspector.compositionHeading")}
    >
      <div className="step-summary-statistics">
        <PromptCompositionBar
          boundaries={[]}
          depth={PromptCompositionDepth.Band}
          drill={null}
          segments={segments}
          split={null}
        />
      </div>
      <StepSummaryMetadata context={exactContext} detail={detail} />
    </StepBlock>
  );
}

/**
 * How the Step ran, at the top of Run details: when it started, how long it
 * took, which model wrote it and what it cost, then the Run it belongs to,
 * what woke it and any state other than a plain finish.
 */
export function StepRunMetadata({
  step,
  exactContext,
  runName,
}: {
  step: DashboardRunStepView;
  exactContext: DashboardStepFullContextView | null;
  runName: string | null;
}) {
  const started = formatLifecycleTimestamp(step.admitted_at);
  const duration = measuredStepDurationMs(step);
  const parts = [
    typeof step.inference_ms === "number" ? t("workbench.stepDialog.thinking", { duration: formatMeasuredWallTime(step.inference_ms) }) : null,
    typeof step.exec_ms === "number" ? t("workbench.stepDialog.execution", { duration: formatMeasuredWallTime(step.exec_ms) }) : null,
  ].filter((part): part is string => part !== null);
  const input = step.input_tokens ?? 0;
  const output = step.output_tokens ?? 0;
  const cached = step.cached_input_tokens ?? 0;
  const model = exactContext?.model_id ?? null;
  const wake = stepWakeReason(step.wake_trigger);
  const mode = step.mode ?? "normal";
  return (
    <div className="step-run-meta">
      <Grid as="dl" columns="implicit" gap="tight-loose" className="step-run-meta-grid">
        {started === null ? null : (
          <div>
            <dt>{t("workbench.stepDialog.metaStart")}</dt>
            <dd><time data-step-time="started" dateTime={started.dateTime} {...hint(`${started.date} ${started.time}`)}>{started.time}</time></dd>
          </div>
        )}
        {duration === null ? null : (
          <div>
            <dt>{t("workbench.stepDialog.metaDuration")}</dt>
            <dd {...whenTruncated()}>{formatMeasuredWallTime(duration)}</dd>
          </div>
        )}
        {model === null ? null : (
          <div>
            <dt>{t("workbench.stepDialog.metaModel")}</dt>
            <dd {...whenTruncated()}>{model}</dd>
          </div>
        )}
        {input === 0 && output === 0 ? null : (
          <div>
            <dt>{t("workbench.stepDialog.metaTokens")}</dt>
            <dd>
              {cached === 0
                ? t("workbench.stepDialog.tokensInOut", { input: formatTokenCount(input), output: formatTokenCount(output) })
                : t("workbench.stepDialog.tokensInOutCached", { input: formatTokenCount(input), cached: formatTokenCount(cached), output: formatTokenCount(output) })}
            </dd>
          </div>
        )}
      </Grid>
      <Text as="p" role="metadata" className="step-run-meta-facts">
        {step.status === STEP_COMPLETED_STATUS ? null : <Text role="tag" tone="tertiary" weight="regular" className={`step-status-state is-${stepDotTone(step.status)}`}>{stepStatusLabel(step.status)}</Text>}
        {mode === "normal" ? null : <span className={`step-mode-badge is-${mode}`}>{stepModeLabel(mode)}</span>}
        {(step.attempt ?? 1) > 1 ? <span className="step-attempt-badge">{t("workbench.stepDetailInspector.attemptBadgeTemplate", { attempt: step.attempt ?? 1 })}</span> : null}
        {runName === null ? null : <span className="step-run-meta-run">{t("workbench.stepDialog.runLabel", { name: runName })}</span>}
        {wake === null ? null : <span {...whenTruncated()}>{wake}</span>}
        {parts.map((part) => <span key={part}>{part}</span>)}
      </Text>
    </div>
  );
}

function RecordedSpan({ step }: { step: DashboardRunStepView }) {
  const started = formatLifecycleTimestamp(step.admitted_at);
  const ended = formatLifecycleTimestamp(step.settled_at);
  if (started === null) return null;
  const startNode = <time data-step-time="admitted" dateTime={started.dateTime} {...hint(started.dateTime)}>{started.time}</time>;
  if (ended === null) return <>{started.date} {startNode}</>;
  const endNode = (
    <>
      {ended.date === started.date ? null : `${ended.date} `}
      <time data-step-time="settled" dateTime={ended.dateTime} {...hint(ended.dateTime)}>{ended.time}</time>
    </>
  );
  return <>{started.date} {startNode} – {endNode}</>;
}

/** The exact identifiers and recorded values that name this Step, each copyable where it is an id. */
export function StepDetailIdentity({
  step,
  detail,
  exactContext,
}: {
  step: DashboardRunStepView;
  detail: DashboardRunStepDetailView | null;
  exactContext: DashboardStepFullContextView | null;
}) {
  const operationId = detail?.decision_operation_id ?? exactContext?.operation_id ?? null;
  const error = detail?.terminal_error ?? null;
  return (
    <DisclosurePanel
      className="step-identity"
      summary={<Text role="metadata" weight="regular" className="step-block-label">{t("workbench.stepDetailInspector.stepIdentityLabel")}</Text>}
    >
      <Grid as="dl" columns="implicit" gap="tight-loose" className="step-identity-grid">
        <dt>{t("workbench.stepDetailInspector.stepLabel")}</dt>
        <dd><IdentityChip value={step.step_id} /></dd>
        <dt>{t("workbench.stepDetailInspector.operationLabel")}</dt>
        <dd>{operationId !== null ? <IdentityChip value={operationId} /> : "—"}</dd>
        <dt>{t("workbench.stepDetailInspector.modelLabel")}</dt>
        <dd><code>{exactContext?.model_id ?? "—"}</code></dd>
        <dt>{t("workbench.stepDetailInspector.parserLabel")}</dt>
        <dd><code>{exactContext?.parser_version ?? "—"}</code></dd>
        <dt>{t("workbench.stepDialog.recordedTimeLabel")}</dt>
        <dd><code><RecordedSpan step={step} /></code></dd>
        {error === null || detail?.status === "partial" || detail?.status === "interrupted" ? null : (
          <>
            <dt>{t("workbench.stepDialog.failureLocationLabel")}</dt>
            <dd><code>{error.location}</code></dd>
          </>
        )}
        {error === null || detail?.status !== "partial" ? null : (
          <>
            <dt>{t("workbench.stepDialog.runtimeNoteLabel")}</dt>
            <dd><code>{error.summary}</code></dd>
          </>
        )}
      </Grid>
    </DisclosurePanel>
  );
}
