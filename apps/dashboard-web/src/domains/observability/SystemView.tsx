import { Grid, Stack } from "@/primitives/StyleUtilities";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { t } from "@/infra/i18n/t";
import { SplitSurfacePane, SplitSurface } from "@/primitives/SplitSurface";
import { AttentionPanel, type AttentionSelection } from "./AttentionPanel";
import { ContextDetailPanel } from "./ContextDetailPanel";
import { ContextsRailPane } from "./ContextsRailPane";
import { RuntimePanel } from "./RuntimePanel";
import { StepChannel } from "./RunStepAxis";
import { RunDetailPanel } from "./RunDetailPanel";
import { RunsRailPane } from "./RunsRailPane";
import { TracesPanel } from "./TracesPanel";
import { UsagePanel } from "./UsagePanel";
import { displayContext } from "./SystemViewPrimitives";
import {
  useAttentionQuery,
  useObservabilityContextRunsQuery,
  useObservabilityContextsQuery,
  useRuntimeHealthQuery,
  useSystemSummaryQuery,
} from "./observabilityQueries";
import type { ObservabilityScope } from "./observabilityScope";

export function SystemView({
  scope,
  channel,
  onSelectScope,
  onSelectChannel,
}: {
  scope: ObservabilityScope;
  channel: StepChannel;
  onSelectScope: (next: ObservabilityScope) => void;
  onSelectChannel: (next: StepChannel) => void;
}) {
  const contextsQuery = useObservabilityContextsQuery();
  const runsQuery = useObservabilityContextRunsQuery(scope.contextId);
  const backendAttention = useAttentionQuery({ contextId: null, runId: null });

  const contexts = contextsQuery.data ?? [];
  const runs = runsQuery.data ?? [];
  const context = contexts.find((entry) => entry.context_id === scope.contextId) ?? null;
  const run = runs.find((entry) => entry.run_id === scope.runId) ?? null;
  const contextLabel = context === null ? scope.contextId : displayContext(context);
  const runLabel = run === null ? scope.runId : interactionTitle(run.name);
  const runLabels = new Map(
    runs.map((entry) => [entry.run_id, interactionTitle(entry.name) || entry.run_id]),
  );

  const selectAttention = (selection: AttentionSelection) =>
    onSelectScope({
      contextId: selection.contextId,
      runId: selection.runId,
      stepIdx: selection.stepIdx,
      stepId: selection.stepId,
    });

  return (
    <Stack gap="normal" className="observability-page">
      {scope.contextId === null ? <>
        <BackendScope onSelectAttention={selectAttention} runLabels={runLabels} />
        <ContextsRailPane attention={backendAttention.data ?? []} onSelectContext={(contextId) => onSelectScope({ contextId, runId: null, stepIdx: null })} query={contextsQuery} selectedContextId={null} />
      </> : <SplitSurface
        className="observability-rail-detail"
        compactMode="master-detail"
        detailOpen={scope.contextId !== null}
      >
        <SplitSurfacePane
          className="observability-rail-pane"
          kind="rail"
          label={
            scope.contextId === null
              ? t("observability.systemView.rail.contextsLabel")
              : t("observability.systemView.rail.runsLabel", {
                  context: contextLabel ?? scope.contextId ?? "",
                })
          }
        >
          <RunsRailPane
            attention={backendAttention.data ?? []}
            contextLabel={contextLabel ?? scope.contextId}
            onSelectRun={(runId) => onSelectScope({ contextId: scope.contextId, runId, stepIdx: null })}
            query={runsQuery}
            selectedRunId={scope.runId}
          />
        </SplitSurfacePane>
        <SplitSurfacePane
          className="observability-detail-pane"
          kind="detail"
          label={t("observability.systemView.rail.detailAriaLabel")}
        >
          <Grid columns="single" gap="normal" className="observability-detail-stack">
            {scope.runId === null ? (
              <ContextDetailPanel
                contextId={scope.contextId}
                onSelectAttention={selectAttention}
                onSelectRun={(runId) =>
                  onSelectScope({ contextId: scope.contextId, runId, stepIdx: null })
                }
                runLabels={runs}
              />
            ) : (
              <RunDetailPanel
                channel={channel}
                focusedStepIdx={scope.stepIdx}
                focusedStepId={scope.stepId ?? null}
                contextId={scope.contextId}
                onSelectAttention={selectAttention}
                onSelectChannel={onSelectChannel}
                onSelectStep={(stepIdx) =>
                  onSelectScope({
                    contextId: scope.contextId,
                    runId: scope.runId,
                    stepIdx,
                  })
                }
                runId={scope.runId}
                runName={runLabel ?? scope.runId}
              />
            )}
          </Grid>
        </SplitSurfacePane>
      </SplitSurface>}
      <UsagePanel key={`usage:${scope.contextId}:${scope.runId}`} scope={scope} />
      <TracesPanel key={`traces:${scope.contextId}:${scope.runId}`} scope={scope} />
    </Stack>
  );
}

function BackendScope({
  runLabels,
  onSelectAttention,
}: {
  runLabels: ReadonlyMap<string, string>;
  onSelectAttention: (selection: AttentionSelection) => void;
}) {
  const attentionQuery = useAttentionQuery({ contextId: null, runId: null });
  const healthQuery = useRuntimeHealthQuery();
  const statsQuery = useSystemSummaryQuery();
  return (
    <>
      <AttentionPanel
        onSelect={onSelectAttention}
        query={attentionQuery}
        runLabels={runLabels}
      />
      <RuntimePanel healthQuery={healthQuery} statsQuery={statsQuery} />
    </>
  );
}
