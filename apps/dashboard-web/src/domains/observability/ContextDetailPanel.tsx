import { useState } from "react";
import { Grid, Text } from "@/primitives/StyleUtilities";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { Briefcase, ListChecks, Pulse, StackSimple } from "@phosphor-icons/react";
import type {
  DashboardInferenceSummaryViewOutput,
  ContextObservabilityViewOutput,
  DashboardAttentionListResponseOutput,
  InferenceObservabilitySummaryViewOutput,
} from "@/generated/ui/schemas";
import { useAppServices } from "@/app/providers";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { ContextNamespacePanel } from "@/domains/workbench/ContextNamespace";
import { t } from "@/infra/i18n/t";
import { AttentionList, needsHandling, type AttentionSelection } from "./AttentionPanel";
import { ContextLifecycleActions } from "./ContextLifecycleActions";
import {
  ExecutionAxis,
  ExecutionChannel,
  ExecutionTotals,
  type ExecutionAxisItem,
} from "./ExecutionAxis";
import { StoreBytesMetric } from "./RuntimePanel";
import {
  Metric,
  Panel,
  PanelBody,
  fmtNum,
  fmtTokens,
} from "./SystemViewPrimitives";
import {
  useAttentionQuery,
  useContextObservabilityQuery,
  useObservabilityConnectionId,
} from "./observabilityQueries";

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

function inferenceToAxisItem(
  run: InferenceObservabilitySummaryViewOutput,
  index: number,
  labels: ReadonlyMap<string, string>,
): ExecutionAxisItem {
  const allUnmeasured =
    run.usage.model_call_count === 0 ||
    run.usage.unmeasured_call_count === run.usage.model_call_count;
  return {
    id: run.inference_id,
    label: labels.get(run.inference_id) ?? run.inference_id,
    shortLabel: t("observability.executionAxis.turnShort", { number: index + 1 }),
    status: run.status,
    inputTokens: allUnmeasured ? null : run.usage.input_tokens,
    cachedInputTokens: allUnmeasured ? null : run.usage.cached_input_tokens,
    uncachedInputTokens: allUnmeasured ? null : run.usage.uncached_input_tokens,
    outputTokens: allUnmeasured ? null : run.usage.output_tokens,
    modelMs: run.model_ms ?? null,
    codeMs: run.code_ms ?? null,
    error: null,
    operationCount: run.operations.call_count,
    failedOperationCount: run.operations.failed_count,
    detailNote: null,
  };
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
  const { openContext } = useWorkspaceNavigation();
  const connectionId = useObservabilityConnectionId();
  const contextQuery = useContextObservabilityQuery(contextId);
  const attentionQuery = useAttentionQuery({ contextId, inferenceId: null });
  const [channel, setChannel] = useState<ExecutionChannel>(ExecutionChannel.TOKENS);
  const labels = new Map(
    runLabels.map((run) => [run.inference_id, interactionTitle(run.name) || run.inference_id]),
  );
  const firstPage = contextQuery.data?.pages[0];
  const namespaceTarget = { connectionId, contextId, inferenceId: null };

  return (
    <>
      <Panel icon={<Briefcase size={16} />} title={t("observability.contextDetail.title")}>
        <PanelBody query={contextQuery}>
          {(data) => {
            const context = data.pages[0];
            if (context === undefined) return null;
            return (
              <Grid columns="single" gap="normal">
                <ContextMetrics context={context} />
                <ExecutionTotals
                  codeMs={context.code_ms}
                  modelMs={context.model_ms}
                  usage={context.usage}
                />
              </Grid>
            );
          }}
        </PanelBody>
      </Panel>
      <Panel icon={<Pulse size={16} />} title={t("observability.contextDetail.inferencesChartTitle")}>
        <PanelBody query={contextQuery}>
          {(data) => {
            const context = data.pages[0];
            if (context === undefined) return null;
            const inferences = data.pages.flatMap((page) => page.inferences);
            return (
              <ExecutionAxis
                channel={channel}
                hasMore={contextQuery.hasNextPage}
                items={inferences.map((run, index) => inferenceToAxisItem(run, index, labels))}
                loadingMore={contextQuery.isFetchingNextPage}
                onLoadMore={() => {
                  void contextQuery.fetchNextPage();
                }}
                onSelectChannel={setChannel}
                onSelectItem={onSelectRun}
                selectedId={null}
                totalCount={context.inference_count}
              />
            );
          }}
        </PanelBody>
      </Panel>
      <Panel icon={<StackSimple size={16} />} title={t("observability.contextDetail.namespaceTitle")}>
        <ContextNamespacePanel api={api} embedded target={namespaceTarget} onNavigate={openContext} />
      </Panel>
      <ContextLifecycleActions
        api={api}
        connectionId={connectionId}
        context={firstPage}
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
          {(data) => {
            const inferences = data.pages.flatMap((page) => page.inferences);
            return (
              <RunComparison
                attention={attentionQuery.data ?? []}
                inferences={inferences}
                labels={labels}
                onSelectRun={onSelectRun}
              />
            );
          }}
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
  inferences,
  labels,
  attention,
  onSelectRun,
}: {
  inferences: readonly InferenceObservabilitySummaryViewOutput[];
  labels: ReadonlyMap<string, string>;
  attention: DashboardAttentionListResponseOutput;
  onSelectRun: (inferenceId: string) => void;
}) {
  const ranked = rankRuns(inferences, attention);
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
                <td>{t(`observability.executionAxis.status.${run.status}`)}</td>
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
