import { useState } from "react";
import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";
import { ListChecks, Pulse } from "@phosphor-icons/react";
import { useAppServices } from "@/app/providers";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { RunCodeRunRows } from "@/domains/personal/WorkCollections";
import { useCodeRuns } from "@/domains/workbench/codeRunQueries";
import { requestSectionLabel } from "@/domains/workbench/format";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { AttentionList, type AttentionSelection } from "./AttentionPanel";
import {
  ExecutionAxis,
  ExecutionChannel,
  ExecutionTotals,
  statusFormOf,
  type ExecutionAxisItem,
} from "./ExecutionAxis";
import {
  Metric,
  Panel,
  PanelBody,
  fmtDurationMs,
  fmtNum,
  fmtTokenOrUnknown,
} from "./SystemViewPrimitives";
import { useAttentionQuery, useObservabilityConnectionId, useRunObservabilityQuery } from "./observabilityQueries";
import type {
  InferenceObservabilityViewOutput,
  ObservedInferenceTurnViewOutput,
} from "@/generated/ui/schemas";

function OperationStatistics({ run }: { run: InferenceObservabilityViewOutput }) {
  const rows = run.summary?.operations.by_name ?? [];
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

function turnToAxisItem(turn: ObservedInferenceTurnViewOutput): ExecutionAxisItem {
  const displayNumber = turn.turn + 1;
  return {
    id: `turn:${turn.turn}`,
    label: t("observability.executionAxis.turnLabel", { number: displayNumber }),
    shortLabel: t("observability.executionAxis.turnShort", { number: displayNumber }),
    status: turn.status,
    inputTokens: turn.input_tokens ?? null,
    cachedInputTokens: turn.cached_input_tokens ?? null,
    uncachedInputTokens: turn.uncached_input_tokens ?? null,
    outputTokens: turn.output_tokens ?? null,
    modelMs: turn.model_ms ?? null,
    codeMs: turn.code_ms ?? null,
    error: turn.error ?? null,
    operationCount: turn.operation_count,
    failedOperationCount: turn.failed_operation_count,
    detailNote: turn.code_run_title ?? null,
  };
}

function FocusedTurnCard({
  turn,
  onOpenCodeRun,
}: {
  turn: ObservedInferenceTurnViewOutput;
  onOpenCodeRun: (codeRunId: string) => void;
}) {
  const form = statusFormOf(turn.status);
  return (
    <Grid columns="single" gap="tight" className="observability-focused-turn">
      <Row align="center" justify="space-between" gap="normal">
        <Cluster gap="normal" align="baseline">
          <h3>{t("observability.runDetail.focusedTurnHeading", { number: turn.turn + 1 })}</h3>
          <span className={`observability-axis-status is-${form}`}>
            {t(`observability.executionAxis.status.${turn.status}`)}
          </span>
        </Cluster>
        {turn.code_run_id ? (
          <Button
            variant="secondary"
            size="sm"
            onClick={() => onOpenCodeRun(turn.code_run_id!)}
          >
            {t("observability.runDetail.openCodeRun")}
          </Button>
        ) : null}
      </Row>
      <Cluster gap="normal" className="perdura-text-metadata">
        <span>
          {t("observability.executionAxis.readoutContext", {
            input: fmtTokenOrUnknown(turn.input_tokens),
            cached: fmtTokenOrUnknown(turn.cached_input_tokens),
          })}
        </span>
        <span>
          {t("observability.executionAxis.readoutOutput", {
            output: fmtTokenOrUnknown(turn.output_tokens),
          })}
        </span>
        <span>
          {t("observability.executionAxis.readoutModel", {
            duration: fmtDurationMs(turn.model_ms),
          })}
        </span>
        <span>
          {t("observability.executionAxis.readoutCode", {
            duration: fmtDurationMs(turn.code_ms),
          })}
        </span>
      </Cluster>
      {turn.sections == null ? null : <Grid columns="implicit" gap="tight" as="dl">
        {Object.entries(turn.sections).map(([name, size]) => {
          const change = turn.section_changes?.[name];
          return <div key={name}>
            <dt>{requestSectionLabel(name)}</dt>
            <dd>{t("workbench.codeRun.characters", { count: size })}{change === undefined ? "" : ` (${change > 0 ? "+" : ""}${fmtNum(change)})`}</dd>
          </div>;
        })}
      </Grid>}
      {turn.code_run_title ? <Text as="p" role="supporting">{turn.code_run_title}</Text> : null}
      {turn.code_run_id === null || turn.code_run_id === undefined ? (
        <Text as="p" role="supporting">{t("observability.runDetail.turnWithoutCodeRun")}</Text>
      ) : null}
      {turn.error ? <Text as="p" role="supporting" className="is-danger">{turn.error}</Text> : null}
    </Grid>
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
  const [channel, setChannel] = useState<ExecutionChannel>(ExecutionChannel.TOKENS);
  const [selectedTurnId, setSelectedTurnId] = useState<string | null>(null);

  const openCodeRun = (codeRunId: string) =>
    openContext(target, "records", { kind: "code_run", codeRunId });

  return (
    <>
      <Panel icon={<Pulse size={16} />} title={runName}>
        <PanelBody query={runQuery}>
          {(data) => {
            const firstPage = data.pages[0];
            const summary = firstPage?.summary;
            if (firstPage === undefined || summary == null) return null;
            const turns = data.pages.flatMap((page) => page.turns);
            const axisItems = turns.map(turnToAxisItem);
            const focusedTurn =
              selectedTurnId === null
                ? null
                : turns.find((turn) => `turn:${turn.turn}` === selectedTurnId) ?? null;
            return (
              <Grid columns="single" gap="normal">
                <Grid columns="implicit" gap="0" className="metric-grid">
                  <Metric
                    label={t("observability.runDetail.statusLabel")}
                    value={t(`observability.executionAxis.status.${summary.status}`)}
                  />
                  <Metric
                    label={t("observability.runDetail.codeRunsLabel")}
                    value={fmtNum(summary.code_run_count)}
                    detail={t("observability.runDetail.failedCodeRunsDetail", {
                      count: fmtNum(summary.failed_code_run_count),
                    })}
                  />
                  <Metric
                    label={t("observability.runDetail.operationsLabel")}
                    value={fmtNum(summary.operations.call_count)}
                    detail={t("observability.runDetail.failedOperationsDetail", {
                      count: fmtNum(summary.operations.failed_count),
                    })}
                  />
                  <Metric
                    label={t("observability.runDetail.warningLabel")}
                    value={fmtNum(summary.warning_count)}
                  />
                  <Metric
                    label={t("observability.runDetail.errorLabel")}
                    value={fmtNum(summary.error_count)}
                  />
                </Grid>

                <Grid columns="single" gap="tight" className="observability-subpanel">
                  <h3>{t("observability.runDetail.chartTitle")}</h3>
                  <ExecutionAxis
                    channel={channel}
                    hasMore={runQuery.hasNextPage}
                    items={axisItems}
                    loadingMore={runQuery.isFetchingNextPage}
                    onLoadMore={() => {
                      void runQuery.fetchNextPage();
                    }}
                    onSelectChannel={setChannel}
                    onSelectItem={(id) => {
                      setSelectedTurnId(id);
                      const chosen = turns.find((turn) => `turn:${turn.turn}` === id);
                      if (chosen?.code_run_id) {
                        openCodeRun(chosen.code_run_id);
                      }
                    }}
                    selectedId={selectedTurnId}
                    totalCount={firstPage.total_turns}
                  />
                  {focusedTurn === null ? null : (
                    <FocusedTurnCard turn={focusedTurn} onOpenCodeRun={openCodeRun} />
                  )}
                </Grid>

                <Grid columns="single" gap="tight" className="observability-subpanel">
                  <h3>{t("observability.runDetail.totalsTitle")}</h3>
                  <ExecutionTotals
                    codeMs={summary.code_ms}
                    modelMs={summary.model_ms}
                    usage={summary.usage}
                  />
                </Grid>
              </Grid>
            );
          }}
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
          {({ pages }) => (
            <RunCodeRunRows
              observedAt={codeRunsQuery.dataUpdatedAt / 1000}
              receivedAt={codeRunsQuery.dataUpdatedAt}
              codeRuns={pages.flatMap((page) => page.items)}
              onOpenCodeRun={openCodeRun}
            />
          )}
        </PanelBody>
        {codeRunsQuery.hasNextPage ? (
          <Button
            variant="secondary"
            disabled={codeRunsQuery.isFetchingNextPage}
            onClick={() => {
              void codeRunsQuery.fetchNextPage();
            }}
          >
            {t("personal.loadMoreCodeRuns")}
          </Button>
        ) : null}
      </Panel>
      <Panel icon={<ListChecks size={16} />} title={t("observability.runDetail.operationStatisticsTitle")}>
        <PanelBody query={runQuery}>
          {(data) => {
            const firstPage = data.pages[0];
            return firstPage === undefined ? null : <OperationStatistics run={firstPage} />;
          }}
        </PanelBody>
      </Panel>
    </>
  );
}
