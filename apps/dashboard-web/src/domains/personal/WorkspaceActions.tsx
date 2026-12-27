import { Grid } from "@/primitives/StyleUtilities";
import { useState, type ReactNode } from "react";
import { Archive, ArrowCounterClockwise, Trash } from "@phosphor-icons/react";
import { useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { FailureNote, failureScope } from "@/infra/platform/failurePresentation";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { useWorkspaceLifecycleMutation } from "./useWorkspaceLifecycleMutation";
import { WorkPinControl } from "./WorkPinControl";
import { contextDirectoryQueryOptions, useContextDetailQuery } from "./contextQueries";

export function WorkspaceActions({ target, lifecycle, title, shown = true, onAction, renderActions }: { target: ContextTarget; lifecycle: string; title?: string | null; shown?: boolean; onAction?: () => void; renderActions: (actions: ReactNode) => ReactNode }) {
  const identityClipboard = useCopyToClipboard();
  const closeMenu = () => onAction?.();
  const { api, connectionLabel } = useConnectionApi(target.connectionId);
  const [confirmation, setConfirmation] = useState<{ owner: ContextTarget; action: "archive" | "delete" | "delete-damaged" } | null>(null);
  // Every listed workspace has these actions, so they ask only while someone sees them.
  const detail = useContextDetailQuery(shown || confirmation !== null ? api : null, target);
  const currentLifecycle = detail.data?.lifecycle ?? lifecycle;
  // The Host archives, restores and deletes workspaces only.
  const workspace = detail.data === undefined || detail.data.layer === "workspace";
  const keptFolder = detail.data?.workspace_folder?.path ?? null;
  const damaged = detail.isError && failureScope(detail.error) === `context:${target.contextId}`;
  const client = useQueryClient();
  const cachedTitle = client.getQueryData(contextDirectoryQueryOptions(api, target.connectionId).queryKey)?.items.find(item => item.context_id === target.contextId)?.title;
  const workspaceTitle = detail.data?.title?.trim() || title?.trim() || cachedTitle?.trim() || null;
  const mutation = useWorkspaceLifecycleMutation(() => setConfirmation(null));
  const belongsToTarget = mutation.variables?.owner.connectionId === target.connectionId && mutation.variables.owner.contextId === target.contextId;
  const pending = belongsToTarget && mutation.isPending;
  const disabled = api === null || !detail.isSuccess || pending;
  const confirm = confirmation?.owner.contextId === target.contextId && confirmation.owner.connectionId === target.connectionId ? confirmation.action : null;
  const invoke = (action: "archive" | "restore" | "delete" | "delete-damaged") => {
    if (api === null || pending || (action !== "delete-damaged" && detail.data === undefined)) return;
    mutation.mutate({ action, api, owner: target, revision: detail.data?.revision, title: workspaceTitle, connectionLabel: connectionLabel ?? null }, {
      onSuccess: () => { if (action === "restore") closeMenu(); },
    });
  };
  const identityReview = confirm === "delete-damaged" && workspaceTitle === null ? <><p><strong>{t("personal.damagedWorkspaceTechnicalId")}</strong></p><code className="field field--readonly">{target.contextId}</code><Button onClick={() => identityClipboard.copy(target.contextId)}>{t(identityClipboard.copied ? "personal.workspaceIdCopied" : "personal.copyWorkspaceId")}</Button>{identityClipboard.failed ? <p role="status">{t("personal.workspaceIdCopyFailed")}</p> : null}{connectionLabel ? <p>{t("personal.damagedWorkspaceConnection", { connection: connectionLabel })}</p> : null}</> : null;
  const actions = <Grid columns="implicit" gap="tight" className="personal-work-action-list" aria-busy={pending || undefined}>
    {damaged ? <>
      <p>{t("personal.damagedWorkspaceRecovery")}</p>
      <Button role="menuitem" variant="row" disabled={api === null || pending} onClick={() => { closeMenu(); setConfirmation({ owner: target, action: "delete-damaged" }); }}><Trash size={16} aria-hidden="true" />{t("personal.deleteDamagedWorkspace")}</Button>
    </> : !workspace && currentLifecycle !== "closing" ? <WorkPinControl target={target} onAction={closeMenu} />
    : currentLifecycle === "closed" ? <>
      <Button role="menuitem" variant="row" disabled={disabled} onClick={() => invoke("restore")}><ArrowCounterClockwise size={16} aria-hidden="true" />{t("personal.restoreWorkspace")}</Button>
      <Button role="menuitem" variant="row" disabled={disabled} aria-label={t("personal.deleteWorkspace")} onClick={() => { closeMenu(); setConfirmation({ owner: target, action: "delete" }); }}><Trash size={16} aria-hidden="true" />{t("personal.deleteWorkspace")}</Button>
    </> : currentLifecycle === "open" ? <>
      <WorkPinControl target={target} onAction={closeMenu} />
      <Button role="menuitem" variant="row" disabled={disabled} aria-label={t("personal.archiveWorkspace")} onClick={() => { closeMenu(); setConfirmation({ owner: target, action: "archive" }); }}><Archive size={16} aria-hidden="true" />{t("personal.archiveWorkspace")}</Button>
    </> : currentLifecycle === "closing" ? <Button role="menuitem" variant="row" disabled>{t("personal.lifecycle.closing")}</Button>
      : <span role="status">{t("personal.archivedReadOnly")}</span>}
    {confirm === null ? <FailureNote failure={belongsToTarget ? mutation.error : null} /> : null}
  </Grid>;
  return <>
    {renderActions(actions)}
    <ConfirmDialog review={identityReview} heightTier={confirm === "delete-damaged" ? "document" : "confirm"} open={confirm !== null} working={pending} title={t(confirm === "delete-damaged" ? "personal.deleteDamagedWorkspaceTitle" : confirm === "delete" ? "personal.deleteWorkspaceTitle" : "personal.archiveWorkspaceTitle", { title: workspaceTitle ?? t("personal.workspaceNameUnavailable") })} detail={[t(confirm === "delete-damaged" ? "personal.deleteDamagedWorkspaceDetail" : confirm === "delete" ? "personal.deleteWorkspaceDetail" : "personal.archiveWorkspaceDetail"), (confirm === "delete" || confirm === "delete-damaged") && keptFolder !== null ? t("personal.deleteWorkspaceFolderKept", { path: keptFolder }) : null].filter((part) => part !== null).join(" ")} confirmLabel={t(confirm === "delete-damaged" ? "personal.deleteDamagedWorkspaceConfirm" : confirm === "delete" ? "personal.deleteWorkspaceConfirm" : "personal.archiveWorkspaceConfirm")} onConfirm={() => { if (confirm !== null) invoke(confirm); }} onCancel={() => { if (!pending) setConfirmation(null); }}><FailureNote failure={belongsToTarget ? mutation.error : null} /></ConfirmDialog>
  </>;
}
