import { Grid } from "@/primitives/StyleUtilities";
import { useRef } from "react";
import { Pause, Play, Stop } from "@phosphor-icons/react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { dashboardContextCancel, dashboardContextPause, dashboardContextResume } from "@/generated/ui/client";
import type { DashboardContextControlRequest } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { ApiError } from "@/infra/platform/apiError";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { ContextQueryView } from "./ContextQueryView";
import { useContextStateQuery } from "./contextQueries";

const controls = { pause: dashboardContextPause, resume: dashboardContextResume, cancel: dashboardContextCancel };
type Action = keyof typeof controls;
type Control = { action: Action; owner: ContextTarget; api: ApiClient; intent: MutationIntent<DashboardContextControlRequest> };

function intentKey(action: Action, owner: ContextTarget) {
  return JSON.stringify([owner.connectionId, owner.contextId, action]);
}

/** Pause or resume and cancel, as items of the workspace's actions menu; onAction closes it once the control has taken. */
export function ContextControls({ api, target, onAction }: { api: ApiClient; target: ContextTarget; onAction?: () => void }) {
  const client = useQueryClient();
  const intents = useRef(new Map<string, MutationIntent<DashboardContextControlRequest>>());
  const query = useContextStateQuery(api, target);
  const mutation = useMutation({
    mutationFn: async ({ action, owner, api: selectedApi, intent }: Control) => {
      const state = await controls[action](owner.contextId, { expected_revision: intent.expected_revision }, mutationRequestOptions(intent), selectedApi.fetch);
      if (state.context_id !== owner.contextId) throw new Error("Context control returned another owner");
      return state;
    },
    onSuccess: async (state, { action, owner }) => {
      intents.current.delete(intentKey(action, owner));
      client.setQueryData(queryKeys.contextState(owner.connectionId, owner.contextId), state);
      await client.invalidateQueries({ queryKey: queryKeys.contextScope(owner.connectionId, owner.contextId) });
      onAction?.();
    },
    onError: async (error, { action, owner }) => {
      if (error instanceof ApiError && error.status === 409) {
        intents.current.delete(intentKey(action, owner));
        await client.invalidateQueries({ queryKey: queryKeys.contextState(owner.connectionId, owner.contextId) });
      }
    },
  });
  if (target.inferenceId !== null) return null;
  const belongsToTarget = mutation.variables?.owner.connectionId === target.connectionId && mutation.variables.owner.contextId === target.contextId;
  const pending = belongsToTarget && mutation.isPending;
  return <ContextQueryView connectionId={target.connectionId} query={query}>{(state) => {
    const invoke = (action: Action) => {
      const key = intentKey(action, target);
      const intent = intents.current.get(key) ?? createMutationIntent({ expected_revision: state.control_revision });
      intents.current.set(key, intent);
      mutation.mutate({ action, owner: target, api, intent });
    };
    return <Grid columns="implicit" gap="normal" className="context-controls personal-work-action-list" aria-busy={pending || undefined}>
      <Button role="menuitem" data-action={state.status === "paused" ? "resume" : "pause"} variant="row" disabled={pending} onClick={() => invoke(state.status === "paused" ? "resume" : "pause")}>{state.status === "paused" ? <Play size={16} aria-hidden="true" /> : <Pause size={16} aria-hidden="true" />}{state.status === "paused" ? t("personal.resumeContext") : t("personal.pauseContext")}</Button>
      {state.status === "working" || state.status === "waiting" || state.status === "paused" ? <Button role="menuitem" data-action="cancel" variant="row" disabled={pending} onClick={() => invoke("cancel")}><Stop size={16} aria-hidden="true" />{t("personal.cancelContextWork")}</Button> : null}
      <FailureNote failure={belongsToTarget ? mutation.error : null} />
    </Grid>;
  }}</ContextQueryView>;
}
