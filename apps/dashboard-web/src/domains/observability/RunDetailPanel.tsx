import { Grid, Inline, Text } from "@/primitives/StyleUtilities";
import { ListChecks, Pulse } from "@phosphor-icons/react";
import { t } from "@/infra/i18n/t";
import { AttentionList, type AttentionSelection } from "./AttentionPanel";
import {
  Metric,
  Panel,
  PanelBody,
  fmtNum,
  fmtPercent,
  fmtTokens,
} from "./SystemViewPrimitives";
import { StepTranscriptReader } from "./StepTranscriptReader";
import { StepChannel, RunStepAxis } from "./RunStepAxis";
import { RunStepDiagnostics } from "./RunStepDiagnostics";
import { useAttentionQuery, useRunObservabilityQuery } from "./observabilityQueries";
import type { RunObservabilityViewOutput } from "@/generated/ui/schemas";
import { stepNumber } from "@/infra/stepNumber";

type ObservedStep = RunObservabilityViewOutput["steps"][number];

function StepTable({
  steps,
  focusedStepIdx,
  onSelectStep,
}: {
  steps: readonly ObservedStep[];
  focusedStepIdx: number | null;
  onSelectStep: (stepIdx: number) => void;
}) {
  if (steps.length === 0) {
    return (
      <Text as="p" role="supporting" className="observability-empty-note">{t("observability.stepAxis.noSteps")}</Text>
    );
  }
  return (
    <div className="observability-table-scroll">
      <table className="observability-step-table">
        <thead>
          <tr>
            <th>{t("observability.stepTable.stepColumn")}</th>
            <th>{t("observability.stepTable.terminalColumn")}</th>
            <th className="num">{t("observability.stepTable.tokensColumn")}</th>
            <th className="num">{t("observability.stepTable.cacheColumn")}</th>
            <th className="num">{t("observability.stepTable.contextColumn")}</th>
            <th className="num">{t("observability.stepTable.executionColumn")}</th>
            <th>{t("observability.stepTable.toolsColumn")}</th>
          </tr>
        </thead>
        <tbody>
          {steps.map((step) => (
            <StepRow
              focused={focusedStepIdx === step.step_seq}
              key={step.step_id}
              onSelect={onSelectStep}
              step={step}
            />
          ))}
        </tbody>
      </table>
    </div>
  );
}

function StepRow({
  step,
  focused,
  onSelect,
}: {
  step: ObservedStep;
  focused: boolean;
  onSelect: (stepIdx: number) => void;
}) {
  const failedTools = step.tools.by_name.filter((tool) => tool.failed_count > 0);
  const contextTotal =
    step.context === null
      ? null
      : step.context.static_prompt.current.characters +
        step.context.data_plane.current.characters +
        step.context.retained_history.current.characters +
        step.context.current_mailbox.current.characters +
        step.context.provider_messages.current.characters;
  const select = () => onSelect(step.step_seq);
  return (
    <tr
      aria-label={t("observability.stepTable.openTranscript", {
        step: stepNumber(step.step_seq),
      })}
      className={`observability-step-row${focused ? " is-focused" : ""}`}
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
      <td className="name">{stepNumber(step.step_seq)}</td>
      <td>
        <Inline as="span" align="center"
          className={`perdura-text-metadata perdura-text-semibold ${`observability-terminal is-${step.terminal.kind ?? "running"}`}`}
        >
          {step.terminal.kind ?? t("observability.stepTable.running")}
        </Inline>
        {step.terminal.error_category ? (
          <code>{step.terminal.error_category}</code>
        ) : null}
        {step.terminal.error_summary ? <small>{step.terminal.error_summary}</small> : null}
        {step.terminal.error_location ? (
          <small>{step.terminal.error_location}</small>
        ) : null}
      </td>
      <td className={`num${step.usage === null ? " is-absent" : ""}`}>
        {step.usage === null
          ? "—"
          : `${fmtTokens(step.usage.input_tokens)} / ${fmtTokens(step.usage.output_tokens)}`}
      </td>
      <td
        className={`num${
          step.usage === null
            ? " is-absent"
            : step.usage.realized_cache_hit
              ? ""
              : " is-danger"
        }`}
      >
        {step.usage === null
          ? "—"
          : step.usage.realized_cache_hit
            ? t("observability.stepTable.cacheHit")
            : t("observability.stepTable.cacheMiss")}
      </td>
      <td className={`num${contextTotal === null ? " is-absent" : ""}`}>
        {contextTotal === null ? "—" : fmtNum(contextTotal)}
      </td>
      <td
        className={`num${
          step.timing.execution_ms === null || step.timing.execution_ms === undefined
            ? " is-absent"
            : ""
        }`}
      >
        {step.timing.execution_ms === null || step.timing.execution_ms === undefined
          ? "—"
          : t("observability.stepAxis.milliseconds", {
              value: fmtNum(step.timing.execution_ms),
            })}
      </td>
      <td>
        {failedTools.length > 0 ? (
          <span className="is-danger">
            {failedTools
              .map((tool) => `${tool.name} ×${tool.failed_count}`)
              .join(", ")}
          </span>
        ) : (
          <span className="is-absent">
            {step.tools.by_name.map((tool) => tool.name).join(", ") || "—"}
          </span>
        )}
      </td>
    </tr>
  );
}

function ToolStatistics({ run }: { run: RunObservabilityViewOutput }) {
  const rows = run.summary.tools.by_name;
  if (rows.length === 0) {
    return (
      <Text as="p" role="supporting" className="observability-empty-note">
        {t("observability.runDetail.noToolCalls")}
      </Text>
    );
  }
  return (
    <div className="observability-table-scroll">
      <table
        aria-label={t("observability.runDetail.toolStatisticsAriaLabel")}
        className="observability-tool-table"
      >
        <thead>
          <tr>
            <th>{t("observability.runDetail.toolColumn")}</th>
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
  runId,
  runName,
  channel,
  focusedStepIdx,
  focusedStepId,
  onSelectChannel,
  onSelectStep,
  onSelectAttention,
}: {
  contextId: string;
  runId: string;
  runName: string;
  channel: StepChannel;
  focusedStepIdx: number | null;
  focusedStepId: string | null;
  onSelectChannel: (channel: StepChannel) => void;
  onSelectStep: (stepIdx: number) => void;
  onSelectAttention: (selection: AttentionSelection) => void;
}) {
  const runQuery = useRunObservabilityQuery(contextId, runId);
  const attentionQuery = useAttentionQuery({ contextId, runId });
  const runLabels = new Map([[runId, runName]]);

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
                  label={t("observability.runDetail.stepsLabel")}
                  value={fmtNum(run.steps.length)}
                  detail={t("observability.runDetail.failedStepsDetail", {
                    count: fmtNum(run.summary.failed_step_count),
                  })}
                />
                <Metric
                  label={t("observability.runDetail.failedStepsLabel")}
                  value={fmtNum(run.summary.failed_step_count)}
                />
                <Metric
                  label={t("observability.runDetail.toolCallsLabel")}
                  value={fmtNum(run.summary.tools.call_count)}
                  detail={t("observability.runDetail.failedToolsDetail", {
                    count: fmtNum(run.summary.tools.failed_count),
                  })}
                />
                <Metric
                  label={t("observability.runDetail.failedToolsLabel")}
                  value={fmtNum(run.summary.tools.failed_count)}
                />
                <Metric
                  label={t("observability.runDetail.infoCallsLabel")}
                  value={fmtNum(
                    run.summary.tools.by_name.find((row) => row.name === "info")
                      ?.call_count ?? 0,
                  )}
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
      <Panel icon={<Pulse size={16} />} title={t("observability.stepAxis.title")}>
        <PanelBody query={runQuery}>
          {(run) => (
            <>
              <RunStepAxis
                channel={channel}
                focusedStepIdx={focusedStepIdx}
                onSelectChannel={onSelectChannel}
                onSelectStep={onSelectStep}
                steps={run.steps}
              />
              <Grid columns="single" gap="tight" className="observability-subpanel">
                <h3>{t("observability.stepTable.title")}</h3>
                <StepTable
                  focusedStepIdx={focusedStepIdx}
                  onSelectStep={onSelectStep}
                  steps={run.steps}
                />
              </Grid>
              <Grid columns="single" gap="tight" className="observability-subpanel">
                <h3>{t("observability.runDetail.toolStatisticsTitle")}</h3>
                <ToolStatistics run={run} />
              </Grid>
              {focusedStepIdx === null
                ? null
                : (() => {
                    const focusedStep = run.steps.find(
                      (step) => step.step_seq === focusedStepIdx,
                    );
                    return focusedStep === undefined ? null : (
                      <RunStepDiagnostics step={focusedStep} />
                    );
                  })()}
            </>
          )}
        </PanelBody>
      </Panel>
      <StepTranscriptReader contextId={contextId} stepIdx={focusedStepIdx} stepId={focusedStepId ?? runQuery.data?.steps.find((step) => step.step_seq === focusedStepIdx)?.step_id ?? null} runId={runId} />
    </>
  );
}
