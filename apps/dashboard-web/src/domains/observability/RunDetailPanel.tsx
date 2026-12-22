import { Grid, Text } from "@/primitives/StyleUtilities";
import { ListChecks, Pulse } from "@phosphor-icons/react";
import { useAppServices } from "@/app/providers";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { RunCodeRunRows } from "@/domains/personal/WorkCollections";
import { useCodeRuns } from "@/domains/workbench/codeRunQueries";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { AttentionList, type AttentionSelection } from "./AttentionPanel";
import {
  Metric,
  Panel,
  PanelBody,
  fmtNum,
  fmtPercent,
  fmtTokens,
} from "./SystemViewPrimitives";
import { useAttentionQuery, useObservabilityConnectionId, useRunObservabilityQuery } from "./observabilityQueries";
import type { InferenceObservabilityViewOutput } from "@/generated/ui/schemas";

function OperationStatistics({ run }: { run: InferenceObservabilityViewOutput }) {
  const rows = run.summary.operations.by_name;
  if (rows.length === 0) {
    return (
      <Text as="p" role="supporting" className="observability-empty-note">
        {t("observability.runDetail.noOperations")}
      </Text>
    );
  }
  return (
    <div className="observability-table-scroll">
      <table
        aria-label={t("observability.runDetail.operationStatisticsTitle")}
        className="observability-operation-table"
      >
        <thead>
          <tr>
            <th>{t("observability.runDetail.operationColumn")}</th>
            <th className="num">{t("observability.runDetail.callsColumn")}</th>
            <th className="num">{t("observability.runDetail.failedColumn")}</th>
            <th className="num">{t("observability.runDetail.totalColumn")}</th>
            <th className="num">{t("observability.runDetail.meanColumn")}</th>
            <th className="num">{t("observability.runDetail.p95Column")}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.name}>
              <td>
                <code>{row.name}</code>
              </td>
              <td className="num">{fmtNum(row.call_count)}</td>
              <td className={`num${row.failed_count > 0 ? " is-danger" : ""}`}>
                {fmtNum(row.failed_count)}
              </td>
              <td className="num">{row.total_duration_ms.toFixed(1)}</td>
              <td className="num">{row.mean_duration_ms.toFixed(1)}</td>
              <td className="num">{row.p95_duration_ms.toFixed(1)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function RunDetailPanel({
  contextId,
  inferenceId,
  runName,
  onSelectAttention,
}: {
  contextId: string;
  inferenceId: string;
  runName: string;
  onSelectAttention: (selection: AttentionSelection) => void;
}) {
  const { api } = useAppServices();
  const { openContext } = useWorkspaceNavigation();
  const target = { connectionId: useObservabilityConnectionId(), contextId, inferenceId };
  const codeRunsQuery = useCodeRuns(api, target);
  const runQuery = useRunObservabilityQuery(contextId, inferenceId);
  const attentionQuery = useAttentionQuery({ contextId, inferenceId });
  const runLabels = new Map([[inferenceId, runName]]);

  return (
    <>
      <Panel icon={<Pulse size={16} />} title={runName}>
        <PanelBody query={runQuery}>
          {(run) => (
            <>
              <Grid columns="implicit" gap="0" className="metric-grid">
                <Metric
                  label={t("observability.runDetail.statusLabel")}
                  value={run.summary.status}
                />
                <Metric
                  label={t("observability.runDetail.codeRunsLabel")}
                  value={fmtNum(run.summary.code_run_count)}
                  detail={t("observability.runDetail.failedCodeRunsDetail", {
                    count: fmtNum(run.summary.failed_code_run_count),
                  })}
                />
                <Metric
                  label={t("observability.runDetail.failedCodeRunsLabel")}
                  value={fmtNum(run.summary.failed_code_run_count)}
                />
                <Metric
                  label={t("observability.runDetail.operationsLabel")}
                  value={fmtNum(run.summary.operations.call_count)}
                  detail={t("observability.runDetail.failedOperationsDetail", {
                    count: fmtNum(run.summary.operations.failed_count),
                  })}
                />
                <Metric
                  label={t("observability.runDetail.failedOperationsLabel")}
                  value={fmtNum(run.summary.operations.failed_count)}
                />
                <Metric
                  label={t("observability.runDetail.tokensLabel")}
                  value={`${fmtTokens(run.summary.usage.input_tokens)} / ${fmtTokens(
                    run.summary.usage.output_tokens,
                  )}`}
                />
                <Metric
                  label={t("observability.runDetail.cacheHitLabel")}
                  value={fmtPercent(run.summary.usage.cache_hit_rate)}
                  detail={t("observability.runDetail.cacheWriteDetail", {
                    writes: fmtTokens(run.summary.usage.cache_write_input_tokens),
                  })}
                />
                <Metric
                  label={t("observability.runDetail.warningLabel")}
                  value={fmtNum(run.summary.warning_count)}
                />
                <Metric
                  label={t("observability.runDetail.errorLabel")}
                  value={fmtNum(run.summary.error_count)}
                />
              </Grid>
            </>
          )}
        </PanelBody>
      </Panel>
      <Panel
        icon={<ListChecks size={16} />}
        title={t("observability.runDetail.attentionTitle")}
      >
        <PanelBody query={attentionQuery}>
          {(groups) => (
            <AttentionList
              groups={groups}
              onSelect={onSelectAttention}
              runLabels={runLabels}
            />
          )}
        </PanelBody>
      </Panel>
      <Panel icon={<Pulse size={16} />} title={t("observability.runDetail.codeRunsLabel")}>
        <PanelBody query={codeRunsQuery}>
          {({ pages }) => <RunCodeRunRows observedAt={codeRunsQuery.dataUpdatedAt / 1000} receivedAt={codeRunsQuery.dataUpdatedAt} codeRuns={pages.flatMap((page) => page.items)} onOpenCodeRun={(codeRunId) => openContext(target, "records", { kind: "code_run", codeRunId })} />}
        </PanelBody>
        {codeRunsQuery.hasNextPage ? <Button variant="secondary" disabled={codeRunsQuery.isFetchingNextPage} onClick={() => { void codeRunsQuery.fetchNextPage(); }}>{t("personal.loadMoreCodeRuns")}</Button> : null}
      </Panel>
      <Panel icon={<ListChecks size={16} />} title={t("observability.runDetail.operationStatisticsTitle")}>
        <PanelBody query={runQuery}>{(run) => <OperationStatistics run={run} />}</PanelBody>
      </Panel>
    </>
  );
}
