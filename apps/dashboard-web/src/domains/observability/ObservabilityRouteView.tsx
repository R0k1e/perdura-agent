import { Cluster, Stack } from "@/primitives/StyleUtilities";
import { RecordedMessageHistory } from "./RecordedMessageHistory";
import { Button } from "@/primitives/Button";
import { useConnectionProjectionStatus } from "@/app/NativeProjectionReconciler";
import { useCallback, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { t } from "@/infra/i18n/t";
import { queryKeys } from "@/infra/query/keys";
import { ObservabilityBreadcrumb } from "./ObservabilityBreadcrumb";
import { ObservabilityVerdict, buildVerdict } from "./ObservabilityVerdict";
import { SystemView } from "./SystemView";
import { StepChannel } from "./RunStepAxis";
import { displayContext, fmtIsoClock } from "./SystemViewPrimitives";
import {
  useAttentionQuery,
  useObservabilityConnectionId,
  useObservabilityContextRunsQuery,
  useObservabilityContextsQuery,
  useRuntimeHealthQuery,
  useSystemSummaryQuery,
} from "./observabilityQueries";
import { EMPTY_SCOPE, type ObservabilityScope } from "./observabilityScope";

export function ObservabilityRouteView() {
  const connectionId = useObservabilityConnectionId();
  return <ConnectionDiagnostics key={connectionId} />;
}

function ConnectionDiagnostics() {
  const queryClient = useQueryClient();
  const connectionId = useObservabilityConnectionId();
  const streaming = useConnectionProjectionStatus(connectionId);
  // The scope is this surface's own state and reaches no URL: the workspace
  // owns the query string this surface shares, and it renders that string from
  // its own snapshot alone (see observabilityScope.ts).
  const [scope, setScope] = useState<ObservabilityScope>(EMPTY_SCOPE);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [channel, setChannel] = useState<StepChannel>(StepChannel.TOKENS);

  const healthQuery = useRuntimeHealthQuery();
  const statsQuery = useSystemSummaryQuery();
  const attentionQuery = useAttentionQuery({ contextId: null, runId: null });
  const contextsQuery = useObservabilityContextsQuery();
  const runsQuery = useObservabilityContextRunsQuery(scope.contextId);

  const refresh = useCallback(() => {
    void queryClient.invalidateQueries({
      queryKey: queryKeys.observabilityForConnection(connectionId),
    });
  }, [connectionId, queryClient]);

  const verdict = buildVerdict({
    attention: attentionQuery.data,
    health: healthQuery.data,
    stats: statsQuery.data,
  });
  const selectedContext = (contextsQuery.data ?? []).find(
    (context) => context.context_id === scope.contextId,
  );
  const selectedRun = (runsQuery.data ?? []).find(
    (run) => run.run_id === scope.runId,
  );
  const contextLabel = selectedContext === undefined ? scope.contextId : displayContext(selectedContext);
  const runLabel = selectedRun?.name || scope.runId;

  return (
    <Stack gap="0" className="context-diagnostics">
      <Cluster className="context-diagnostics-toolbar">{
        <><Button variant="ghost" onClick={refresh}>{t("observability.verdict.refresh")}</Button><span className={`chip observability-stream${streaming ? "" : " is-off"}`}><i aria-hidden="true" />{t(streaming ? "observability.verdict.streamFollowing" : "observability.verdict.streamDisconnected")}</span><Button variant="ghost" aria-pressed={historyOpen} onClick={() => setHistoryOpen((open) => !open)}>{t("personal.recordedMessages")}</Button><ObservabilityBreadcrumb
          contextId={scope.contextId}
          contextLabel={contextLabel}
          onSelectBackend={() => setScope({ contextId: null, runId: null, stepIdx: null })}
          onSelectContext={() =>
            setScope({ contextId: scope.contextId, runId: null, stepIdx: null })
          }
          runId={scope.runId}
          runLabel={runLabel}
        /></>
      }</Cluster>
      <ObservabilityVerdict
        onSelect={(selection) =>
          setScope({
            contextId: selection.contextId,
            runId: selection.runId,
            stepIdx: selection.stepIdx,
      stepId: selection.stepId,
          })
        }
        sampledAt={fmtIsoClock(statsQuery.data?.timestamp)}
        verdict={verdict}
      />
      <div className="context-diagnostics-body">
        {historyOpen && connectionId !== null ? <RecordedMessageHistory connectionId={connectionId} contextId={scope.contextId} /> : <SystemView key={connectionId}
          channel={channel}
          onSelectChannel={setChannel}
          onSelectScope={setScope}
          scope={scope}
        />}
      </div>
    </Stack>
  );
}
