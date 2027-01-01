import { Grid } from "@/primitives/StyleUtilities";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import type { ApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { useContextChannelsQuery } from "@/domains/channels/channelQueries";
import { sendChannelMessage } from "@/domains/channels/channelCommands";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { TextField } from "@/primitives/TextField";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { ContextQueryView } from "./ContextQueryView";

export function CreateApplicationRequest({ api, target, onClose, onNavigate }: { api: ApiClient; target: ContextTarget; onClose: () => void; onNavigate: (target: ContextTarget, page: ContextPage, focus: ContextFocus | null) => void }) {
  const [goal, setGoal] = useState("");
  const [attempt, setAttempt] = useState<{ message: string; channelId: string; idempotencyKey: string } | null>(null);
  const client = useQueryClient();
  const channels = useContextChannelsQuery(api, target.connectionId, target.contextId);
  const mutation = useMutation({ mutationFn: async (request: { message: string; channelId: string; idempotencyKey: string }) => {
    if (target.inferenceId !== null) throw new Error("An application request requires a live Context");
    const result = await sendChannelMessage(api, { contextId: target.contextId, channelId: request.channelId }, { message: request.message, attachments: [], reply_to_message_id: null }, request);
    await client.invalidateQueries({ queryKey: queryKeys.contextScope(target.connectionId, target.contextId) });
    onNavigate(target, "conversation", { kind: "message", channelId: request.channelId, messageId: result.message_id });
    onClose();
  } });
  return <AppDialog open heightTier="form" title={t("personal.createApplication")} onClose={() => { if (!mutation.isPending) onClose(); }}><ContextQueryView connectionId={target.connectionId} query={channels}>{(items) => {
    const channel = items.find((item) => item.is_default);
    return channel === undefined ? <p role="status">{t("personal.applicationChannelUnavailable")}</p> : <Grid as="form" columns="implicit" gap="loose" className="context-resource-grant-form" onSubmit={(event) => { event.preventDefault(); if (goal.trim() === "" || mutation.isPending) return; const message = t("personal.applicationRequestMessage", { goal: goal.trim() }); const request = attempt?.message === message && attempt.channelId === channel.channel_id ? attempt : createMutationIntent({ message, channelId: channel.channel_id }); setAttempt(request); mutation.mutate(request); }}>
      <TextField multiline rows={5} label={t("personal.applicationGoal")} hint={t("personal.applicationRequestHelp")} value={goal} onChange={setGoal} disabled={mutation.isPending} />
      <FailureNote failure={mutation.error} />
      <Button type="submit" variant="primary" disabled={goal.trim() === "" || mutation.isPending}>{t("personal.sendApplicationRequest")}</Button>
    </Grid>;
  }}</ContextQueryView></AppDialog>;
}
