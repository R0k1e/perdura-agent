import { Cluster, Grid, Text } from "@/primitives/StyleUtilities";
import { useId, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { dashboardContextCreate } from "@/generated/ui/client";
import type { DashboardContextCreateRequest } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { TextField } from "@/primitives/TextField";
import { Button } from "@/primitives/Button";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { BackendDirectoryPicker } from "@/domains/files/BackendDirectoryPicker";

export function CreateWorkDialog({ api, connectionId, onCreated, onClose }: { api: ApiClient; connectionId: string; onCreated: (target: ContextTarget) => void; onClose: () => void }) {
  const [name, setName] = useState("");
  const [instructions, setInstructions] = useState("");
  const [useFolder, setUseFolder] = useState(false);
  const [folder, setFolder] = useState<string | null>(null);
  const [attempt, setAttempt] = useState<MutationIntent<DashboardContextCreateRequest> | null>(null);
  const client = useQueryClient();
  const formId = useId();
  const mutation = useMutation({ mutationFn: async (request: MutationIntent<DashboardContextCreateRequest>) => {
    const created = await dashboardContextCreate({ ...(request.name === undefined ? {} : { name: request.name }), instructions: request.instructions, ...(request.folder === undefined ? {} : { folder: request.folder }) }, mutationRequestOptions(request), api.fetch);
    void client.invalidateQueries({ queryKey: queryKeys.contextDirectory(connectionId) });
    void client.invalidateQueries({ queryKey: queryKeys.contextAttention(connectionId) });
    onCreated({ connectionId, contextId: created.context_id, inferenceId: null });
    onClose();
  } });
  const chosenFolder = useFolder ? folder : null;
  const incomplete = (name.trim() === "" && instructions.trim() === "") || (useFolder && folder === null);
  // The submit sits in the dialog footer, so the fields scroll beneath it and it is never hidden; a folder browser takes the taller tier.
  return <AppDialog open heightTier={useFolder ? "document" : "form"} title={t("personal.createWork")} onClose={() => { if (!mutation.isPending) onClose(); }}
    actions={<Button type="submit" form={formId} variant="primary" disabled={incomplete || mutation.isPending}>{t(mutation.isPending ? "personal.creatingWork" : "personal.createWork")}</Button>}>
    <Grid as="form" columns="implicit" gap="loose" id={formId} className="context-resource-grant-form" onSubmit={(event) => {
      event.preventDefault(); if (incomplete || mutation.isPending) return;
      const payload = { ...(name.trim() === "" ? {} : { name: name.trim() }), instructions, ...(chosenFolder === null ? {} : { folder: chosenFolder }) };
      const request = attempt !== null && attempt.name === payload.name && attempt.instructions === payload.instructions && attempt.folder === payload.folder ? attempt : createMutationIntent(payload);
      setAttempt(request); mutation.mutate(request);
    }}>
      <p>{t("personal.newWorkHint")}</p>
      <TextField label={t("personal.newWorkName")} value={name} onChange={setName} disabled={mutation.isPending} />
      <TextField multiline rows={4} label={t("personal.newWorkInstructions")} value={instructions} onChange={setInstructions} disabled={mutation.isPending} />
      <Cluster as="label" wrap="nowrap" gap="normal"><CheckboxControl checked={useFolder} disabled={mutation.isPending} onChange={(event) => setUseFolder(event.target.checked)} /><span>{t("personal.newWorkUseFolder")}</span></Cluster>
      {useFolder ? <Grid columns="single" gap="normal" className="create-work-folder">
        <BackendDirectoryPicker initialPath={null} open onSelectionChange={setFolder} api={api} connectionId={connectionId} />
        <Text as="p" role="supporting" className="create-work-folder-note">{t("personal.newWorkFolderNote")}</Text>
      </Grid> : null}
      <FailureNote failure={mutation.error} />
    </Grid>
  </AppDialog>;
}
