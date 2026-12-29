import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { useState, type ReactNode } from "react";
import type { DashboardCodeRunPromptViewOutput, DashboardCodeRunViewOutput, DashboardOperationRecordViewOutput, DashboardOperationViewOutput, DashboardProviderMessageViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { formatLifecycleParts } from "@/primitives/timeFormat";
import { Button } from "@/primitives/Button";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { IdentityChip } from "@/primitives/IdentityChip";
import { RecordedOutput, RecordedOutputTone } from "@/primitives/RecordedOutput";
import { RecordedValue } from "@/primitives/RecordedValue";
import {
  providerMessageBlockField,
  providerMessageCharacterCount,
  ProviderMessageCallsView,
  ProviderMessageContentView,
} from "@/primitives/ProviderMessageContent";
import { hint, whenTruncated } from "@/primitives/tooltip";
import { ReadState, type CodeRunRead } from "./CodeRunDetailBody";
import { parseRecordedJson } from "./codeRunDetailModel";
import { codeRunDurationMs, codeRunStatusLabel, codeRunTone, formatMeasuredWallTime, formatTokenCount, operationOutcomeLabel } from "./format";

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return <div><dt>{label}</dt><dd {...whenTruncated()}>{children}</dd></div>;
}

/** When the CodeRun started, how long it took, which model wrote it and what it cost, then who submitted it and any state other than a plain finish. */
function CodeRunMetadata({ codeRun, inferenceName, onOpenInference }: { codeRun: DashboardCodeRunViewOutput; inferenceName: string | null; onOpenInference: (inferenceId: string) => void }) {
  const inferenceId = codeRun.inference_id;
  const started = formatLifecycleParts(codeRun.started_at ?? codeRun.submitted_at);
  const duration = codeRunDurationMs(codeRun);
  const { usage } = codeRun;
  const tokens = usage == null ? null : { input: formatTokenCount(usage.input_tokens), output: formatTokenCount(usage.output_tokens) };
  return (
    <div className="code-run-meta">
      <Grid as="dl" columns="implicit" gap="tight-loose" className="code-run-meta-grid">
        {started === null ? null : <Fact label={t("workbench.codeRun.started")}><time dateTime={started.dateTime} {...hint(`${started.date} ${started.time}`)}>{started.time}</time></Fact>}
        {duration === null ? null : <Fact label={t("workbench.codeRun.duration")}>{formatMeasuredWallTime(duration)}</Fact>}
        {usage?.model_id == null ? null : <Fact label={t("workbench.codeRun.model")}>{usage.model_id}</Fact>}
        {usage == null || tokens === null ? null : <Fact label={t("workbench.codeRun.tokens")}>{usage.cached_input_tokens === 0 ? t("workbench.codeRun.tokensInOut", tokens) : t("workbench.codeRun.tokensInOutCached", { ...tokens, cached: formatTokenCount(usage.cached_input_tokens) })}</Fact>}
      </Grid>
      <Text as="p" role="metadata" className="code-run-meta-facts">
        {codeRun.status === "succeeded" ? null : <Text role="tag" tone="tertiary" weight="regular" className={`code-run-status-state is-${codeRunTone(codeRun.status)}`}>{codeRunStatusLabel(codeRun.status)}</Text>}
        {inferenceId != null && inferenceName !== null ? <Button variant="link" size="sm" onClick={() => onOpenInference(inferenceId)}>{t("workbench.codeRun.inferenceLabel", { name: inferenceName })}</Button> : codeRun.origin === "inference" ? null : <span>{t(`workbench.codeRun.origin.${codeRun.origin}`)}</span>}
        {codeRun.inference_ms == null ? null : <span>{t("workbench.codeRun.thinking", { duration: formatMeasuredWallTime(codeRun.inference_ms) })}</span>}
        {codeRun.execution_ms == null ? null : <span>{t("workbench.codeRun.execution", { duration: formatMeasuredWallTime(codeRun.execution_ms) })}</span>}
      </Text>
    </div>
  );
}

/**
 * One recorded payload. The projection bounds these server-side, so a cut
 * excerpt is not whole JSON and is shown exactly as recorded.
 */
function OperationPayload({ excerpt }: { excerpt: string }) {
  const parsed = parseRecordedJson(excerpt);
  return parsed === undefined ? <RecordedOutput className="code-run-operation-raw" text={excerpt} /> : <RecordedValue value={parsed} />;
}

function OperationDetails({ operation, expanded, showName }: { operation: DashboardOperationRecordViewOutput; expanded: boolean; showName: boolean }) {
  const sourceLine = operation.source_line ?? null;
  const result = operation.result_excerpt ?? null;
  return <>
    <Cluster as="span" wrap="nowrap" align="baseline" gap="normal">
      {showName ? <span className="code-run-operation-name">{operation.name}</span> : null}
      <Text role="tag" weight="regular" className={`code-run-operation-outcome is-${operation.outcome ?? "pending"}`}>{operation.outcome === null ? t(operation.certainty === "running" ? "workbench.codeRun.operationRunning" : "workbench.codeRun.operationPending") : operationOutcomeLabel(operation.outcome)}</Text>
      {operation.outcome === null || operation.certainty !== "may_have_run" ? null : <Text role="tag" weight="regular" className="code-run-operation-outcome is-unknown">{t("workbench.codeRun.operationMayHaveRun")}</Text>}
      <Inline as="span" gap="tight" className="code-run-operation-meta">
        {sourceLine === null ? null : <span>{t("workbench.codeRun.atLine", { line: sourceLine })}</span>}
        {operation.duration_ms == null ? null : <span>{formatMeasuredWallTime(operation.duration_ms)}</span>}
      </Inline>
    </Cluster>
    <Grid as="span" columns="implicit" gap="tight-normal" className="code-run-operation-excerpts">
      {operation.tool_call && operation.args_excerpt === "{}" ? null : <>
        <span>{t("workbench.codeRun.operationArgs")}</span>
        {expanded ? <OperationPayload excerpt={operation.args_excerpt} /> : <code>{operation.args_excerpt}</code>}
      </>}
      {result === null ? null : <>
        <span>{t(operation.tool_call ? "workbench.codeRun.toolResult" : "workbench.codeRun.operationResult")}</span>
        {expanded ? <OperationPayload excerpt={result} /> : <code>{result}</code>}
      </>}
    </Grid>
  </>;
}

/**
 * One Operation as a card: its name, how it ended, its line and duration, and
 * the excerpts it was called with and answered. Pressing the card opens the
 * excerpts as the values they carry and locates its line in the code.
 */
function OperationCard({ operation, selected, onLocate }: { operation: DashboardOperationViewOutput; selected: boolean; onLocate: (line: number) => void }) {
  const [expanded, setExpanded] = useState(false);
  const sourceLine = operation.source_line ?? null;
  return (
    <Grid columns="implicit" className={`code-run-operation${selected ? " is-selected" : ""}`} data-operation={operation.operation_id}>
      <Grid as="button" columns="implicit" gap="tight"
        aria-expanded={expanded}
        aria-pressed={sourceLine === null ? undefined : selected}
        className="code-run-operation-main"
        onClick={() => {
          setExpanded((value) => !value);
          if (sourceLine !== null) onLocate(sourceLine);
        }}
        type="button"
      >
        <OperationDetails operation={operation} expanded={expanded} showName />
      </Grid>
      {operation.error_summary == null ? null : <RecordedOutput className="code-run-operation-error" text={operation.error_summary} tone={RecordedOutputTone.Error} />}
      {expanded ? operation.effects.map((effect) => (
        <Grid key={effect.operation_id} columns="implicit" gap="tight" className="code-run-operation-effect" data-operation={effect.operation_id}>
          <OperationDetails operation={effect} expanded showName={effect.name !== operation.name} />
          {effect.error_summary == null ? null : <RecordedOutput className="code-run-operation-error" text={effect.error_summary} tone={RecordedOutputTone.Error} />}
        </Grid>
      )) : null}
    </Grid>
  );
}

function operationGroups(operations: readonly DashboardOperationViewOutput[]) {
  const ids = new Set(operations.map((operation) => operation.operation_id));
  const groups = new Map<string | null, DashboardOperationViewOutput[]>();
  for (const operation of operations) {
    const parent = operation.parent_operation_id;
    const key = parent != null && ids.has(parent) ? parent : null;
    const group = groups.get(key);
    if (group === undefined) groups.set(key, [operation]);
    else group.push(operation);
  }
  return groups;
}

/** The Operations in the order they were raised, each one's own Operations under it. */
function OperationTree({ groups, parentId, locatedLine, onLocate }: { groups: ReturnType<typeof operationGroups>; parentId: string | null; locatedLine: number | null; onLocate: (line: number) => void }) {
  const children = groups.get(parentId);
  if (children === undefined) return null;
  return <Grid columns="implicit" gap="tight" className={parentId === null ? "code-run-operations" : "code-run-operations is-nested"}>
    {children.map((operation) => <div key={operation.operation_id}>
      <OperationCard onLocate={onLocate} operation={operation} selected={operation.source_line != null && operation.source_line === locatedLine} />
      <OperationTree locatedLine={locatedLine} onLocate={onLocate} groups={groups} parentId={operation.operation_id} />
    </div>)}
  </Grid>;
}

export function PromptMessages({ messages }: { messages: readonly DashboardProviderMessageViewOutput[] }) {
  return (
    <Grid columns="single" gap="0">
      {messages.map((message, index) => (
        <section className="code-run-prompt-message" key={`${message.role}:${index}`}>
          <Row align="baseline" gap="tight-normal" className="perdura-text-metadata">
            <code>{message.role}</code>
            {message.tool_call_id === null ? null : <code>{message.tool_call_id}</code>}
            <span>{t("workbench.codeRun.characters", { count: providerMessageCharacterCount(message.content) })}</span>
          </Row>
          <ProviderMessageContentView
            className="code-run-prompt-text"
            content={message.content}
            renderMediaBlock={(block, blockIndex) => <p key={blockIndex}>{t("workbench.codeRun.promptMedia", { mediaType: providerMessageBlockField(block, "media_type"), path: providerMessageBlockField(block, "path") })}</p>}
          />
          <ProviderMessageCallsView
            calls={message.tool_calls}
            className="code-run-prompt-text"
            renderLabel={(call) => <p><code>{call.name}</code></p>}
          />
        </section>
      ))}
    </Grid>
  );
}

/** What the model read before it wrote this code. The raw records hold it, so it is read only when asked for. */
function RecordedPrompt({ connectionId, prompt, requested, onRequest }: { connectionId: string; prompt: CodeRunRead<DashboardCodeRunPromptViewOutput>; requested: boolean; onRequest: () => void }) {
  const messages = prompt.data?.messages;
  return <section>
    <h3 className="perdura-text-label perdura-text-semibold code-run-heading">{t("workbench.codeRun.promptHeading")}</h3>
    {requested ? <>
      <ReadState connectionId={connectionId} read={prompt} />
      {prompt.data?.inputs.length ? <Grid columns="single" gap="tight">
        <Text role="label">{t("workbench.codeRun.inputs")}</Text>
        {prompt.data.inputs.map((input) => <DisclosurePanel key={input.meta.message_id}
          summary={<span>{input.meta.name} · {input.meta.authority} · {input.meta.at}</span>}>
          <RecordedValue value={input} />
        </DisclosurePanel>)}
      </Grid> : null}
      {messages === null ? <Text as="p" role="supporting">{t("workbench.codeRun.promptNotRecorded")}</Text> : messages === undefined ? null : <PromptMessages messages={messages} />}
    </> : <Button onClick={onRequest} size="sm" variant="secondary">{t("workbench.codeRun.loadPrompt")}</Button>}
  </section>;
}

function CodeRunIdentity({ codeRun }: { codeRun: DashboardCodeRunViewOutput }) {
  return (
    <DisclosurePanel summary={<Text role="metadata" weight="regular">{t("workbench.codeRun.identifiers")}</Text>}>
      <Grid as="dl" columns="implicit" gap="tight-loose" className="code-run-identity-grid">
        <dt>{t("workbench.codeRun.heading")}</dt><dd><IdentityChip value={codeRun.code_run_id} /></dd>
        {codeRun.inference_id === null ? null : <><dt>{t("workbench.codeRun.inference")}</dt><dd><IdentityChip value={codeRun.inference_id} /></dd></>}
        {codeRun.subscription_id == null ? null : <><dt>{t("workbench.codeRun.subscription")}</dt><dd><IdentityChip value={codeRun.subscription_id} /></dd></>}
      </Grid>
    </DisclosurePanel>
  );
}

/** Run details of one CodeRun: how it ran, the Operations it raised, what the model had read, and the identifiers that name it. */
export function CodeRunDetailRecords({ connectionId, codeRun, inferenceName, onOpenInference, locatedLine, onLocateLine, promptQuery, promptRequested, onRequestPrompt }: {
  connectionId: string;
  codeRun: DashboardCodeRunViewOutput;
  inferenceName: string | null;
  onOpenInference: (inferenceId: string) => void;
  locatedLine: number | null;
  onLocateLine: (line: number) => void;
  promptQuery: CodeRunRead<DashboardCodeRunPromptViewOutput>;
  promptRequested: boolean;
  onRequestPrompt: () => void;
}) {
  const { operations } = codeRun;
  return (
    <Grid as="section" columns="single" gap="normal" className="code-run-records">
      <CodeRunMetadata codeRun={codeRun} inferenceName={inferenceName} onOpenInference={onOpenInference} />
      {operations.length === 0 ? null : (
        <section>
          <h3 className="perdura-text-label perdura-text-semibold code-run-heading">{t("workbench.codeRun.operations")}<small>{operations.length}</small></h3>
          <OperationTree locatedLine={locatedLine} onLocate={onLocateLine} groups={operationGroups(operations)} parentId={null} />
        </section>
      )}
      {codeRun.origin === "inference" ? <RecordedPrompt connectionId={connectionId} onRequest={onRequestPrompt} prompt={promptQuery} requested={promptRequested} /> : null}
      <CodeRunIdentity codeRun={codeRun} />
    </Grid>
  );
}
