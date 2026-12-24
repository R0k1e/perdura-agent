import { Grid, Stack } from "@/primitives/StyleUtilities";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { t } from "@/infra/i18n/t";
import { SplitSurfacePane, SplitSurface } from "@/primitives/SplitSurface";
import { AttentionPanel, type AttentionSelection } from "./AttentionPanel";
import { ContextDetailPanel } from "./ContextDetailPanel";
import { ContextsRailPane } from "./ContextsRailPane";
import { RuntimePanel } from "./RuntimePanel";
import { RunDetailPanel } from "./RunDetailPanel";
import { RunsRailPane } from "./RunsRailPane";
import { TracesPanel } from "./TracesPanel";
import { UsagePanel } from "./UsagePanel";
import { displayContext } from "./SystemViewPrimitives";
import {
  useAttentionQuery,
  useObservabilityConnectionId,
  useObservabilityContextRunsQuery,
  useObservabilityContextsQuery,
  useRuntimeHealthQuery,
  useSystemSummaryQuery,
} from "./observabilityQueries";
import type { ObservabilityScope } from "./observabilityScope";

/** Activating an attention group lands on its Inference and opens the CodeRun that failed, in one movement. */
export function useSelectAttention(onSelectScope: (next: ObservabilityScope) => void) {
  const connectionId = useObservabilityConnectionId();
  const { openContext } = useWorkspaceNavigation();
  return (selection: AttentionSelection) => {
    onSelectScope({ contextId: selection.contextId, inferenceId: selection.inferenceId });
    if (selection.codeRunId !== null) openContext({ connectionId, contextId: selection.contextId, inferenceId: selection.inferenceId }, "records", { kind: "code_run", codeRunId: selection.codeRunId });
  };
}

export function SystemView({
  scope,
  onSelectScope,
}: {
  scope: ObservabilityScope;
  onSelectScope: (next: ObservabilityScope) => void;
}) {
  const contextsQuery = useObservabilityContextsQuery();
  const runsQuery = useObservabilityContextRunsQuery(scope.contextId);
  const backendAttention = useAttentionQuery({ contextId: null, inferenceId: null });

  const contexts = contextsQuery.data ?? [];
  const runs = runsQuery.data ?? [];
  const context = contexts.find((entry) => entry.context_id === scope.contextId) ?? null;
  const run = runs.find((entry) => entry.inference_id === scope.inferenceId) ?? null;
  const contextLabel = context === null ? scope.contextId : displayContext(context);
  const runLabel = run === null ? scope.inferenceId : interactionTitle(run.name);
  const runLabels = new Map(
    runs.map((entry) => [entry.inference_id, interactionTitle(entry.name) || entry.inference_id]),
  );

  const selectAttention = useSelectAttention(onSelectScope);

  return (
    <Stack gap="normal" className="observability-page">
      {scope.contextId === null ? <>
        <BackendScope onSelectAttention={selectAttention} runLabels={runLabels} />
        <ContextsRailPane attention={backendAttention.data ?? []} onSelectContext={(contextId) => onSelectScope({ contextId, inferenceId: null })} query={contextsQuery} selectedContextId={null} />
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
            onSelectRun={(inferenceId) => onSelectScope({ contextId: scope.contextId, inferenceId })}
            query={runsQuery}
            selectedRunId={scope.inferenceId}
          />
        </SplitSurfacePane>
        <SplitSurfacePane
          className="observability-detail-pane"
          kind="detail"
          label={t("observability.systemView.rail.detailAriaLabel")}
        >
          <Grid columns="single" gap="normal" className="observability-detail-stack">
            {scope.inferenceId === null ? (
              <ContextDetailPanel
                contextId={scope.contextId}
                onSelectAttention={selectAttention}
                onSelectRun={(inferenceId) =>
                  onSelectScope({ contextId: scope.contextId, inferenceId })
                }
                runLabels={runs}
              />
            ) : (
              <RunDetailPanel
                contextId={scope.contextId}
                onSelectAttention={selectAttention}
                inferenceId={scope.inferenceId}
                runName={runLabel ?? scope.inferenceId}
              />
            )}
          </Grid>
        </SplitSurfacePane>
      </SplitSurface>}
      <UsagePanel key={`usage:${scope.contextId}:${scope.inferenceId}`} scope={scope} />
      <TracesPanel key={`traces:${scope.contextId}:${scope.inferenceId}`} scope={scope} />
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
  const attentionQuery = useAttentionQuery({ contextId: null, inferenceId: null });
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
