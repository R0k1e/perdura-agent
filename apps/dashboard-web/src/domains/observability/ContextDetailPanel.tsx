import { Grid, Text } from "@/primitives/StyleUtilities";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { Briefcase, ListChecks } from "@phosphor-icons/react";
import type {
  DashboardInferenceSummaryViewOutput,
  ContextObservabilityViewOutput,
} from "@/generated/ui/schemas";
import { useAppServices } from "@/app/providers";
import { t } from "@/infra/i18n/t";
import { AttentionList, needsHandling, type AttentionSelection } from "./AttentionPanel";
import { ContextLifecycleActions } from "./ContextLifecycleActions";
import { StoreBytesMetric } from "./RuntimePanel";
import {
  Metric,
  Panel,
  PanelBody,
  fmtNum,
  fmtPercent,
  fmtTokens,
} from "./SystemViewPrimitives";
import {
  useAttentionQuery,
  useContextObservabilityQuery,
  useObservabilityConnectionId,
} from "./observabilityQueries";
import type {
  DashboardAttentionListResponseOutput,
  InferenceObservabilitySummaryViewOutput,
} from "@/generated/ui/schemas";

/**
 * Which Run to investigate, said in the order the reader should read it: a
 * Run with open attention comes first, then one with recorded failures. The
 * Context scope exists to answer that question, so the answer is the ordering
 * rather than something the reader sorts for themselves.
 */
export function rankRuns(
  runs: readonly InferenceObservabilitySummaryViewOutput[],
  attention: DashboardAttentionListResponseOutput,
): readonly InferenceObservabilitySummaryViewOutput[] {
  const attentionByRun = new Map<string, number>();
  for (const group of attention) {
    if (!needsHandling(group) || group.inference_id === null || group.inference_id === undefined) {
      continue;
    }
    attentionByRun.set(
      group.inference_id,
      (attentionByRun.get(group.inference_id) ?? 0) + group.occurrence_count,
    );
  }
  return [...runs].sort((left, right) => {
    const leftAttention = attentionByRun.get(left.inference_id) ?? 0;
    const rightAttention = attentionByRun.get(right.inference_id) ?? 0;
    if (leftAttention !== rightAttention) {
      return rightAttention - leftAttention;
    }
    const leftFailures = left.failed_code_run_count + left.operations.failed_count;
    const rightFailures = right.failed_code_run_count + right.operations.failed_count;
    if (leftFailures !== rightFailures) {
      return rightFailures - leftFailures;
    }
    return right.error_count - left.error_count;
  });
}

export function ContextDetailPanel({
  contextId,
  runLabels,
  onSelectRun,
  onSelectAttention,
}: {
  contextId: string;
  runLabels: readonly DashboardInferenceSummaryViewOutput[];
  onSelectRun: (inferenceId: string) => void;
  onSelectAttention: (selection: AttentionSelection) => void;
}) {
  const { api } = useAppServices();
  const connectionId = useObservabilityConnectionId();
  const contextQuery = useContextObservabilityQuery(contextId);
  const attentionQuery = useAttentionQuery({ contextId, inferenceId: null });
  const labels = new Map(
    runLabels.map((run) => [run.inference_id, interactionTitle(run.name) || run.inference_id]),
  );

  return (
    <>
      <Panel icon={<Briefcase size={16} />} title={t("observability.contextDetail.title")}>
        <PanelBody query={contextQuery}>{(context) => <ContextMetrics context={context} />}</PanelBody>
      </Panel>
      <ContextLifecycleActions
        api={api}
        connectionId={connectionId}
        context={contextQuery.data}
        contextId={contextId}
      />
      <Panel
        icon={<ListChecks size={16} />}
        title={t("observability.contextDetail.attentionTitle")}
      >
        <PanelBody query={attentionQuery}>
          {(groups) => (
            <AttentionList
              groups={groups}
              onSelect={onSelectAttention}
              runLabels={labels}
            />
          )}
        </PanelBody>
      </Panel>
      <Panel
        icon={<Briefcase size={16} />}
        note={t("observability.contextDetail.comparisonDetail")}
        title={t("observability.contextDetail.comparisonTitle")}
      >
        <PanelBody query={contextQuery}>
          {(context) => (
            <RunComparison
              attention={attentionQuery.data ?? []}
              context={context}
              labels={labels}
              onSelectRun={onSelectRun}
            />
          )}
        </PanelBody>
      </Panel>
    </>
  );
}

function ContextMetrics({ context }: { context: ContextObservabilityViewOutput }) {
  return (
    <Grid columns="implicit" gap="0" className="metric-grid">
      <Metric
        label={t("observability.contextDetail.runsLabel")}
        value={`${fmtNum(context.inference_count)} / ${fmtNum(context.code_run_count)}`}
        detail={t("observability.contextDetail.runsDetail")}
      />
      <Metric
        label={t("observability.contextDetail.failedLabel")}
        value={`${fmtNum(context.failed_inference_count)} / ${fmtNum(context.failed_code_run_count)}`}
        detail={t("observability.contextDetail.runsDetail")}
      />
      <Metric
        label={t("observability.contextDetail.operationsLabel")}
        value={fmtNum(context.operations.call_count)}
        detail={t("observability.contextDetail.failedOperationsDetail", {
          count: fmtNum(context.operations.failed_count),
        })}
      />
      <Metric
        label={t("observability.contextDetail.tokensLabel")}
        value={`${fmtTokens(context.usage.input_tokens)} / ${fmtTokens(context.usage.output_tokens)}`}
      />
      <Metric
        label={t("observability.contextDetail.cacheHitLabel")}
        value={fmtPercent(context.usage.cache_hit_rate)}
        detail={t("observability.contextDetail.cacheWriteDetail", {
          writes: fmtTokens(context.usage.cache_write_input_tokens),
        })}
      />
      <Metric
        label={t("observability.contextDetail.diagnosticsLabel")}
        value={`${fmtNum(context.warning_count)} / ${fmtNum(context.error_count)}`}
      />
      <StoreBytesMetric
        detail={t("observability.contextDetail.stateDetail")}
        figure={context.state_bytes}
        label={t("observability.contextDetail.stateLabel")}
      />
      <StoreBytesMetric
        detail={t("observability.contextDetail.subtreeDetail", {
          count: fmtNum(context.subtree_context_count),
        })}
        figure={context.subtree_state_bytes}
        label={t("observability.contextDetail.subtreeLabel")}
      />
    </Grid>
  );
}

function RunComparison({
  context,
  labels,
  attention,
  onSelectRun,
}: {
  context: ContextObservabilityViewOutput;
  labels: ReadonlyMap<string, string>;
  attention: DashboardAttentionListResponseOutput;
  onSelectRun: (inferenceId: string) => void;
}) {
  const ranked = rankRuns(context.inferences, attention);
  if (ranked.length === 0) {
    return (
      <Text as="p" role="supporting" className="observability-empty-note">
        {t("observability.contextDetail.noRunSummaries")}
      </Text>
    );
  }
  const attentionByRun = new Map<string, number>();
  for (const group of attention) {
    if (group.inference_id === null || group.inference_id === undefined) {
      continue;
    }
    attentionByRun.set(
      group.inference_id,
      (attentionByRun.get(group.inference_id) ?? 0) + 1,
    );
  }
  return (
    <div className="observability-table-scroll">
      <table
        aria-label={t("observability.contextDetail.comparisonAriaLabel")}
        className="observability-run-table"
      >
        <thead>
          <tr>
            <th>{t("observability.contextDetail.runColumn")}</th>
            <th>{t("observability.contextDetail.statusColumn")}</th>
            <th className="num">{t("observability.contextDetail.tokensColumn")}</th>
            <th className="num">{t("observability.contextDetail.operationsColumn")}</th>
            <th className="num">{t("observability.contextDetail.failuresColumn")}</th>
            <th className="num">{t("observability.contextDetail.warningsColumn")}</th>
          </tr>
        </thead>
        <tbody>
          {ranked.map((run) => {
            const openGroups = attentionByRun.get(run.inference_id) ?? 0;
            const select = () => onSelectRun(run.inference_id);
            return (
              <tr
                aria-label={t("observability.contextDetail.openRun", {
                  run: labels.get(run.inference_id) ?? run.inference_id,
                })}
                className="observability-run-row"
                key={run.inference_id}
                onClick={select}
                onKeyDown={(event) => {
                  if (event.key !== "Enter" && event.key !== " ") {
                    return;
                  }
                  event.preventDefault();
                  select();
                }}
                role="button"
                tabIndex={0}
              >
                <td className="name">
                  {labels.get(run.inference_id) ?? run.inference_id}
                  {openGroups > 0 ? (
                    <span className="chip is-blocked attention-count">
                      {t("observability.attention.occurrenceCount", {
                        count: fmtNum(openGroups),
                      })}
                    </span>
                  ) : null}
                </td>
                <td>{run.status}</td>
                <td className="num">
                  {fmtTokens(run.usage.input_tokens)} / {fmtTokens(run.usage.output_tokens)}
                </td>
                <td className="num">{fmtNum(run.operations.call_count)}</td>
                <td
                  className={`num${
                    run.failed_code_run_count + run.operations.failed_count > 0
                      ? " is-danger"
                      : ""
                  }`}
                >
                  {fmtNum(run.failed_code_run_count + run.operations.failed_count)}
                </td>
                <td className="num">
                  {fmtNum(run.warning_count)} / {fmtNum(run.error_count)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
