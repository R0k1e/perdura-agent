import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { getDashboardRunsExecutionEventsUrl } from "@/generated/ui/client";
import { DashboardRunExecutionEvent, type DashboardRunExecutionEventOutput } from "@/generated/ui/schemas";
import { openManagedEventSource } from "@/infra/eventSourceLifecycle";
import type { ApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";

export function useRunExecutionStream(api: ApiClient | null, target: ContextTarget) {
  const client = useQueryClient();
  const owner = JSON.stringify([target.connectionId, target.contextId, target.runId]);
  const [observation, setObservation] = useState<{ owner: string; event: DashboardRunExecutionEventOutput } | null>(null);
  useEffect(() => {
    if (api === null || target.runId === null) return;
    const runId = target.runId;
    const runKey = queryKeys.contextRun(target.connectionId, target.contextId, runId);
    const stream = openManagedEventSource({ api, url: api.url(getDashboardRunsExecutionEventsUrl(target.contextId, runId)), eventNames: ["step_started", "step_settled", "phase_changed", "keepalive"], reconnectOnError: true,
      onOpen: () => { void client.invalidateQueries({ queryKey: runKey }); },
      onMessage: (frame) => {
        let value: unknown;
        try { value = JSON.parse(frame.data); } catch { return false; }
        const parsed = DashboardRunExecutionEvent.safeParse(value);
        if (!parsed.success || parsed.data.context_id !== target.contextId || parsed.data.run_id !== runId || parsed.data.kind === "keepalive") return false;
        setObservation({ owner, event: parsed.data });
        void client.invalidateQueries({ queryKey: runKey });
        void client.invalidateQueries({ queryKey: queryKeys.contextRuns(target.connectionId, target.contextId) });
        void client.invalidateQueries({ queryKey: queryKeys.contextProgress(target.connectionId, target.contextId) });
        return false;
      },
    });
    return stream.close;
  }, [api, target.connectionId, target.contextId, target.runId, client, owner]);
  return observation?.owner === owner ? observation.event : null;
}
