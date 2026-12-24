import { useCallback, useContext, useEffect, useSyncExternalStore } from "react";
import { QueryClientContext, type QueryClient } from "@tanstack/react-query";
import type { DashboardContextDetailViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { takesMessages, type ClosedAgentRefusal } from "@/infra/platform/agentOpenness";

const isDetail = (key: readonly unknown[]) => key[0] === "contexts" && key[2] === "context" && key[4] === "detail";
const isSettings = (key: readonly unknown[]) => key[0] === "settings" && key[1] === "scoped" && key[3] === "context";

function reopensOnMessage(client: QueryClient, contextId: string): boolean {
  return client.getQueryCache().findAll({ predicate: (query) => isDetail(query.queryKey) && query.queryKey[3] === contextId })
    .some((query) => {
      const agent = query.state.data as DashboardContextDetailViewOutput | undefined;
      return agent !== undefined && agent.lifecycle !== "open" && takesMessages(agent);
    });
}

function Recovery({ client, refusal }: { client: QueryClient; refusal: ClosedAgentRefusal }) {
  // The page read the Agent as open, so what it shows is out of date.
  useEffect(() => {
    void client.invalidateQueries({ predicate: ({ queryKey: key }) => (isDetail(key) || isSettings(key)) && (refusal.reason === "ancestor_not_open" || key[isDetail(key) ? 3 : 4] === refusal.context_id) });
  }, [client, refusal.context_id, refusal.lifecycle, refusal.reason]);
  const subscribe = useCallback((changed: () => void) => client.getQueryCache().subscribe(changed), [client]);
  const reopens = useSyncExternalStore(subscribe, () => reopensOnMessage(client, refusal.context_id));
  return reopens ? <p className="failure-note__context">{t("failure.closedAgentRecovery")}</p> : null;
}

/** What a person can do about a request a closed Agent refused, once the Agent's own read states it. */
export function ClosedAgentRecovery({ refusal }: { refusal: ClosedAgentRefusal }) {
  const client = useContext(QueryClientContext);
  return client === undefined ? null : <Recovery client={client} refusal={refusal} />;
}
