import { Grid } from "@/primitives/StyleUtilities";
import { useRef, useState, type ReactNode } from "react";
import { Archive, ArrowCounterClockwise, Trash } from "@phosphor-icons/react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useWorkDirectoryPreferences } from "@/app/workDirectoryPreferences";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { dashboardWorkspacesArchive, dashboardWorkspacesRestore, dashboardWorkspacesDelete, dashboardWorkspacesDeleteDamaged } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { ApiError } from "@/infra/platform/apiError";
import { FailureNote, failureScope } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { WorkPinControl } from "./WorkPinControl";
import { contextDirectoryQueryOptions, useContextDetailQuery } from "./contextQueries";

type Action = "archive" | "restore" | "delete" | "delete-damaged";
type Invocation = { action: Action; owner: ContextTarget; api: ApiClient; intent: MutationIntent<{ expected_revision?: number }>; title: string | null; connectionLabel: string | null };
const intentKey = (owner: ContextTarget, action: Action) => JSON.stringify([owner.connectionId, owner.contextId, action]);

export function WorkspaceActions({ target, lifecycle, title, onAction, presentation = "list", renderActions }: { target: ContextTarget; lifecycle: string; title?: string | null; onAction?: () => void; presentation?: "list" | "menu"; renderActions?: (actions: ReactNode) => ReactNode }) {
  const { retainBackupReceipt } = useWorkspaceShellStore();
  const identityClipboard = useCopyToClipboard();
  const closeMenu = () => onAction?.();
  const { api, connectionLabel } = useConnectionApi(target.connectionId);
  const detail = useContextDetailQuery(api, target);
  const currentLifecycle = detail.data?.lifecycle ?? lifecycle;
  // The Host archives, restores and deletes workspaces only.
  const workspace = detail.data === undefined || detail.data.layer === "workspace";
  const keptFolder = detail.data?.workspace_folder?.path ?? null;
  const damaged = detail.isError && failureScope(detail.error) === `context:${target.contextId}`;
  const client = useQueryClient();
  const cachedTitle = client.getQueryData(contextDirectoryQueryOptions(api, target.connectionId).queryKey)?.items.find(item => item.context_id === target.contextId)?.title;
  const workspaceTitle = detail.data?.title?.trim() || title?.trim() || cachedTitle?.trim() || null;
  const { removeDeletedPins } = useWorkDirectoryPreferences();
  const { openPersonalPage } = useWorkspaceNavigation();
  const intents = useRef(new Map<string, Invocation["intent"]>());
  const [confirmation, setConfirmation] = useState<{ owner: ContextTarget; action: "archive" | "delete" | "delete-damaged" } | null>(null);
  const mutation = useMutation({
    mutationFn: async ({ action, owner, api: selectedApi, intent }: Invocation) => {
      const options = mutationRequestOptions(intent);
      if (action === "delete-damaged") return dashboardWorkspacesDeleteDamaged(owner.contextId, { confirmed_workspace_id: owner.contextId, acknowledge_retained_private_backup: true }, options, selectedApi.fetch);
      if (action === "delete") return dashboardWorkspacesDelete(owner.contextId, {}, options, selectedApi.fetch);
      if (intent.expected_revision === undefined) throw new Error("A lifecycle action requires its observed revision");
      const body = { expected_revision: intent.expected_revision };
      if (action === "restore") return dashboardWorkspacesRestore(owner.contextId, body, options, selectedApi.fetch);
      return dashboardWorkspacesArchive(owner.contextId, body, { wait_for_archived: true }, options, selectedApi.fetch);
    },
    onError: async (error, { action, owner }) => {
      if (error instanceof ApiError && error.status === 409) {
        intents.current.delete(intentKey(owner, action));
        await client.invalidateQueries({ queryKey: queryKeys.contextScope(owner.connectionId, owner.contextId) });
      }
    },
    onSuccess: async (result, { action, owner, title: operationTitle, connectionLabel: operationConnectionLabel }) => {
      if (action === "delete-damaged" && "backup_location" in result && typeof result.backup_location === "string") {
        retainBackupReceipt({ owner, title: operationTitle, connectionLabel: operationConnectionLabel, location: result.backup_location });
      }
      if ((action === "delete" || action === "delete-damaged") && "deleted_context_ids" in result) removeDeletedPins(owner.connectionId, result.deleted_context_ids);
      intents.current.delete(intentKey(owner, action));
      setConfirmation(current => current?.owner.contextId === owner.contextId && current.owner.connectionId === owner.connectionId ? null : current);
      await client.invalidateQueries();
      if (action === "restore" && target.contextId === owner.contextId && target.connectionId === owner.connectionId) closeMenu();
      if ((action === "delete" || action === "delete-damaged") && "deleted_context_ids" in result) {
        const current = useWorkspaceStore.getState();
        const selected = current.selectedContextTarget;
        if ((current.activeCenterKind === "work" || current.activeCenterKind === "app") && selected !== null && selected.connectionId === owner.connectionId && result.deleted_context_ids.includes(selected.contextId)) openPersonalPage("home");
      }
    },
  });
  const belongsToTarget = mutation.variables?.owner.connectionId === target.connectionId && mutation.variables.owner.contextId === target.contextId;
  const pending = belongsToTarget && mutation.isPending;
  const disabled = api === null || !detail.isSuccess || pending;
  const confirm = confirmation?.owner.contextId === target.contextId && confirmation.owner.connectionId === target.connectionId ? confirmation.action : null;
  const invoke = (action: Action) => {
    if (api === null || pending || (action !== "delete-damaged" && detail.data === undefined)) return;
    const key = intentKey(target, action);
    const intent = intents.current.get(key) ?? createMutationIntent(action === "delete-damaged" ? {} : { expected_revision: detail.data?.revision });
    intents.current.set(key, intent);
    mutation.mutate({ action, owner: target, api, intent, title: workspaceTitle, connectionLabel: connectionLabel ?? null });
  };
  const identityReview = confirm === "delete-damaged" && workspaceTitle === null ? <><p><strong>{t("personal.damagedWorkspaceTechnicalId")}</strong></p><code className="field field--readonly">{target.contextId}</code><Button onClick={() => identityClipboard.copy(target.contextId)}>{t(identityClipboard.copied ? "personal.workspaceIdCopied" : "personal.copyWorkspaceId")}</Button>{identityClipboard.failed ? <p role="status">{t("personal.workspaceIdCopyFailed")}</p> : null}{connectionLabel ? <p>{t("personal.damagedWorkspaceConnection", { connection: connectionLabel })}</p> : null}</> : null;
  const actionRole = presentation === "menu" ? "menuitem" : undefined;
  const actions = <Grid columns="implicit" gap="tight" className="personal-work-action-list" aria-busy={pending || undefined}>
    {damaged ? <>
      <p>{t("personal.damagedWorkspaceRecovery")}</p>
      <Button role={actionRole} variant="row" disabled={api === null || pending} onClick={() => { closeMenu(); setConfirmation({ owner: target, action: "delete-damaged" }); }}><Trash size={16} aria-hidden="true" />{t("personal.deleteDamagedWorkspace")}</Button>
    </> : !workspace && currentLifecycle !== "closing" ? <WorkPinControl target={target} onAction={closeMenu} role={actionRole} />
    : currentLifecycle === "closed" ? <>
      <Button role={actionRole} variant="row" disabled={disabled} onClick={() => invoke("restore")}><ArrowCounterClockwise size={16} aria-hidden="true" />{t("personal.restoreWorkspace")}</Button>
      <Button role={actionRole} variant="row" disabled={disabled} aria-label={t("personal.deleteWorkspace")} onClick={() => { closeMenu(); setConfirmation({ owner: target, action: "delete" }); }}><Trash size={16} aria-hidden="true" />{t("personal.deleteWorkspace")}</Button>
    </> : currentLifecycle === "open" ? <>
      <WorkPinControl target={target} onAction={closeMenu} role={actionRole} />
      <Button role={actionRole} variant="row" disabled={disabled} aria-label={t("personal.archiveWorkspace")} onClick={() => { closeMenu(); setConfirmation({ owner: target, action: "archive" }); }}><Archive size={16} aria-hidden="true" />{t("personal.archiveWorkspace")}</Button>
    </> : currentLifecycle === "closing" ? <Button role={actionRole} variant="row" disabled>{t("personal.lifecycle.closing")}</Button>
      : <span role="status">{t("personal.archivedReadOnly")}</span>}
    {confirm === null ? <FailureNote failure={belongsToTarget ? mutation.error : null} /> : null}
  </Grid>;
  return <>
    {renderActions === undefined ? actions : renderActions(actions)}
    <ConfirmDialog review={identityReview} heightTier={confirm === "delete-damaged" ? "document" : "confirm"} open={confirm !== null} working={pending} title={t(confirm === "delete-damaged" ? "personal.deleteDamagedWorkspaceTitle" : confirm === "delete" ? "personal.deleteWorkspaceTitle" : "personal.archiveWorkspaceTitle", { title: workspaceTitle ?? t("personal.workspaceNameUnavailable") })} detail={[t(confirm === "delete-damaged" ? "personal.deleteDamagedWorkspaceDetail" : confirm === "delete" ? "personal.deleteWorkspaceDetail" : "personal.archiveWorkspaceDetail"), (confirm === "delete" || confirm === "delete-damaged") && keptFolder !== null ? t("personal.deleteWorkspaceFolderKept", { path: keptFolder }) : null].filter((part) => part !== null).join(" ")} confirmLabel={t(confirm === "delete-damaged" ? "personal.deleteDamagedWorkspaceConfirm" : confirm === "delete" ? "personal.deleteWorkspaceConfirm" : "personal.archiveWorkspaceConfirm")} onConfirm={() => { if (confirm !== null) invoke(confirm); }} onCancel={() => { if (!pending) setConfirmation(null); }}><FailureNote failure={belongsToTarget ? mutation.error : null} /></ConfirmDialog>
  </>;
}
