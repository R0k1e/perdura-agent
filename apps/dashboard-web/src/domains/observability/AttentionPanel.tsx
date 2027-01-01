import { Cluster, Grid } from "@/primitives/StyleUtilities";
import { Database, WarningOctagon } from "@phosphor-icons/react";
import type { UseQueryResult } from "@tanstack/react-query";
import { t } from "@/infra/i18n/t";
import { LeafCard } from "@/primitives/LeafCard";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { Panel, PanelBody, fmtClock, fmtNum } from "./SystemViewPrimitives";
import type { AttentionGroupViewOutput, DashboardAttentionListResponseOutput, RuntimeDiagnosticCodeOutput } from "@/generated/ui/schemas";
import { codeRunNumber } from "@/infra/codeRunNumber";
import { modelFailureReason, codeRunFailureReason } from "@/infra/platform/failurePresentation";

export type AttentionSelection = {
  contextId: string;
  inferenceId: string;
  codeRunId: string | null;
};

const DIAGNOSTIC_WORDS = {
  "namespace_generation.write_failed": "namespaceWriteFailed",
  "run.child_fault": "runChildFault",
  "context.owner_failed": "contextOwnerFailed",
  "context.residency_failed": "contextResidencyFailed",
  "context.execution_failed": "contextExecutionFailed",
  "context.builtin_pin_retained": "builtinPinRetained",
  "sandbox.restart": "sandboxRestart",
  "inference.retry": "inferenceRetry",
  "inference.retry_exhausted": "inferenceRetryExhausted",
  "inference.failed": "inferenceFailed",
  "schedule.reconcile_failed": "scheduleReconcileFailed",
  "host.heartbeat_overdue": "hostHeartbeatOverdue",
} as const satisfies Record<RuntimeDiagnosticCodeOutput, string>;

/** Whether a group still needs handling: a superseded one is history, listed and never counted. */
export function needsHandling(group: AttentionGroupViewOutput): boolean {
  return group.superseded !== true;
}

/** What a group is, in the reader's language, from its kind and typed code. */
export function groupTitle(group: AttentionGroupViewOutput): string {
  switch (group.kind) {
    case "inference_error":
      return t("observability.attention.inferenceErrorTitle");
    case "code_run_error":
      return t("observability.attention.codeRunErrorTitle");
    case "operation_failure":
      return t("observability.attention.operationFailureTitle", { operation: group.subject });
    case "diagnostic":
      return group.diagnostic_code == null
        ? t("observability.attention.diagnosticTitle", { code: group.subject })
        : t(`observability.attention.diagnostic.${DIAGNOSTIC_WORDS[group.diagnostic_code]}.title`);
    case "context_unavailable":
      return t("observability.attention.contextUnavailableTitle");
    case "input_waits":
      return t("observability.attention.inputWaitsTitle");
  }
}

/**
 * Why a group happened, in the reader's language, from its typed facts. The
 * recorded summary is the developer's sentence and is not shown here.
 */
export function groupSentence(group: AttentionGroupViewOutput): string {
  const modelFailure = group.provider_code == null ? null : { code: group.provider_code, attempts: group.attempts ?? null };
  switch (group.kind) {
    case "inference_error":
    case "code_run_error":
      return codeRunFailureReason({ category: group.error_category ?? null, failure_code: group.failure_code ?? null, model_failure: modelFailure });
    case "operation_failure":
      return t("observability.attention.operationFailureSentence");
    case "diagnostic":
      if (modelFailure !== null) return modelFailureReason(modelFailure);
      return group.diagnostic_code == null
        ? t("failure.codeRun.unknown")
        : t(`observability.attention.diagnostic.${DIAGNOSTIC_WORDS[group.diagnostic_code]}.sentence`);
    case "context_unavailable":
      return t(`observability.attention.unavailableCause.${group.cause ?? "owner_failed"}`);
    case "input_waits":
      return t("observability.attention.inputWaitsSentence");
  }
}

// A group is reachable exactly when the observation named the Run that owns
// it. One that did not is still stated — it happened — but it opens nothing.
export function selectionFor(group: AttentionGroupViewOutput): AttentionSelection | null {
  if (
    group.context_id === null ||
    group.context_id === undefined ||
    group.inference_id === null ||
    group.inference_id === undefined
  ) {
    return null;
  }
  return {
    contextId: group.context_id,
    inferenceId: group.inference_id,
    codeRunId: group.latest_code_run_id ?? null,
  };
}

function AttentionWhere({
  group,
  runLabel,
}: {
  group: AttentionGroupViewOutput;
  runLabel: string | null;
}) {
  return (
    <Cluster as="span" gap="tight" className="perdura-text-metadata attention-where">
      {runLabel === null ? (
        <span>{t("observability.attention.unownedScope")}</span>
      ) : (
        <code>{runLabel}</code>
      )}
      {group.latest_code_run_number === null || group.latest_code_run_number === undefined ? null : (
        <code>
          {t("observability.attention.codeRunLabel", { codeRun: codeRunNumber(group.latest_code_run_number) })}
        </code>
      )}
      <span>{groupSentence(group)}</span>
    </Cluster>
  );
}

function AttentionRow({
  group,
  runLabel,
  onSelect,
}: {
  group: AttentionGroupViewOutput;
  runLabel: string | null;
  onSelect: (selection: AttentionSelection) => void;
}) {
  const selection = selectionFor(group);
  const body = (
    <>
      <Grid as="span" columns="single" gap="tight" className="attention-main">
        <Cluster as="span" gap="normal" className="attention-title">
          {groupTitle(group)}
          {group.occurrence_count > 1 ? (
            <span className="chip is-blocked attention-count">
              {t("observability.attention.occurrenceCount", {
                count: fmtNum(group.occurrence_count),
              })}
            </span>
          ) : null}
          {needsHandling(group) ? null : (
            <span className="chip attention-superseded">{t("observability.attention.superseded")}</span>
          )}
        </Cluster>
        <AttentionWhere group={group} runLabel={runLabel} />
      </Grid>
      <Grid as="span" columns="single" gap="tight" className="perdura-text-metadata attention-when">
        <b>{fmtClock(group.last_occurred_at)}</b>
        {group.occurrence_count > 1 ? (
          <span>
            {t("observability.attention.firstSeen", {
              time: fmtClock(group.first_occurred_at),
            })}
          </span>
        ) : null}
      </Grid>
    </>
  );
  const tone = !needsHandling(group) ? "neutral" : group.severity === "warning" ? "wait" : "danger";
  if (selection === null) {
    return <LeafCard className="attention-row" contentClassName="attention-row-content" tone={tone}>{body}</LeafCard>;
  }
  return (
    <LeafCard as="button" className="attention-row" contentClassName="attention-row-content" onClick={() => onSelect(selection)} tone={tone}>
      {body}
    </LeafCard>
  );
}

// The group carries the Run's own name, resolved where the Context state that
// defines it was already open. The caller's labels win only when it holds a
// fresher one for the Run it has loaded.
function runLabelFor(
  group: AttentionGroupViewOutput,
  runLabels: ReadonlyMap<string, string>,
): string | null {
  if (group.inference_id === null || group.inference_id === undefined) {
    return null;
  }
  return runLabels.get(group.inference_id) ?? group.inference_name ?? group.inference_id;
}

export function AttentionList({
  groups,
  runLabels,
  onSelect,
}: {
  groups: DashboardAttentionListResponseOutput;
  runLabels: ReadonlyMap<string, string>;
  onSelect: (selection: AttentionSelection) => void;
}) {
  if (groups.length === 0) {
    return (
      <SurfaceEmptyState
        body={t("observability.attention.emptyDetail")}
        icon={<Database aria-hidden="true" size={20} />}
        title={t("observability.attention.emptyTitle")}
      />
    );
  }
  return (
    <Grid columns="single" gap="0" className="attention-list">
      {groups.map((group) => (
        <AttentionRow
          group={group}
          key={`${group.context_id ?? ""}:${group.inference_id ?? ""}:${group.kind}:${group.subject}`}
          onSelect={onSelect}
          runLabel={runLabelFor(group, runLabels)}
        />
      ))}
    </Grid>
  );
}

export function AttentionPanel({
  query,
  runLabels,
  onSelect,
}: {
  query: UseQueryResult<DashboardAttentionListResponseOutput>;
  runLabels: ReadonlyMap<string, string>;
  onSelect: (selection: AttentionSelection) => void;
}) {
  // Superseded groups are listed as history and not counted.
  const groups = (query.data ?? []).filter(needsHandling);
  const errors = groups.filter((group) => group.severity === "error").length;
  return (
    <Panel
      icon={<WarningOctagon size={16} />}
      note={
        query.status === "success"
          ? t("observability.attention.countNote", {
              errors: fmtNum(errors),
              warnings: fmtNum(groups.length - errors),
            })
          : undefined
      }
      title={t("observability.attention.title")}
    >
      <PanelBody query={query}>
        {(data) => (
          <AttentionList groups={data} onSelect={onSelect} runLabels={runLabels} />
        )}
      </PanelBody>
    </Panel>
  );
}
