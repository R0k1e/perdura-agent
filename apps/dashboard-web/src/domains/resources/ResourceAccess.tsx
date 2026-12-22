import { Grid, Row } from "@/primitives/StyleUtilities";
import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient, type UseQueryResult } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { dashboardContextResourceGrants, dashboardPatchContextResourceGrants } from "@/generated/ui/client";
import type { ContextResourceGrantOutput, ContextResourceGrantsPatchRequest, DashboardWorkspaceDirectoryViewOutput, DashboardContextResourceGrantsViewOutput } from "@/generated/ui/schemas";
import { requireApiClient } from "@/infra/platform/apiClient";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { contextDirectoryQueryOptions } from "@/domains/personal/contextQueries";
import type { ExportedResourceOutput } from "@/generated/ui/schemas";
import { Select } from "@/primitives/Select";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { ProductSection } from "@/shell/ProductPage";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";

export type ResourceAccessSelection = Readonly<{ kind: "context" } | { kind: "memory" } | { kind: "export"; export: ExportedResourceOutput }>;

export function ResourceAccess({ target, resource }: { target: ContextTarget; resource: ResourceAccessSelection }) {
  const { api } = useConnectionApi(target.connectionId);
  const client = useQueryClient();
  const liveSource = target.inferenceId === null && (resource.kind !== "export" || resource.export.context_id === target.contextId);
  const directory = useQuery({ ...contextDirectoryQueryOptions(api, target.connectionId), enabled: api !== null && liveSource });
  const key = [...queryKeys.contextScope(target.connectionId, target.contextId), "resource-grants"];
  const pending = useRef<{ fingerprint: string; intent: MutationIntent<ContextResourceGrantsPatchRequest> } | null>(null);
  const query = useQuery({ queryKey: key, queryFn: ({ signal }) => dashboardContextResourceGrants(target.contextId, { signal }, requireApiClient(api, "Context resource grants").fetch), enabled: api !== null && liveSource });
  const mutation = useMutation({ mutationFn: async ({ document, grants }: { document: DashboardContextResourceGrantsViewOutput; grants: ContextResourceGrantOutput[] }) => {
    if (target.inferenceId !== null || document.read_only || document.context_id !== target.contextId) throw new Error("Resource grants require their live source Context");
    const request = { expected_revision: document.revision, resource_grants: grants };
    const fingerprint = JSON.stringify([target, request]);
    const intent = pending.current?.fingerprint === fingerprint ? pending.current.intent : createMutationIntent(request);
    pending.current = { fingerprint, intent };
    const result = await dashboardPatchContextResourceGrants(target.contextId, request, mutationRequestOptions(intent), requireApiClient(api, "Context resource grant write").fetch);
    pending.current = null;
    client.setQueryData(key, result);
    await client.invalidateQueries({ queryKey: queryKeys.contextScope(target.connectionId, target.contextId) });
  } });
  if (!liveSource) return null;
  if (api === null) return <SourceUnavailable />;
  const recipientLabels = directory.data?.items.map((item) => ({ value: item.context_id, label: item.title ?? t("personal.unavailable") })) ?? [];
  const recipients = directory.data?.items.filter((item) => item.context_id !== target.contextId && item.availability === "available").map((item) => ({ value: item.context_id, label: item.title ?? t("personal.unavailable") })) ?? [];
  return <ProductSection title={t(`personal.sharing.resources.${resource.kind}.title`)}>
    <p>{t(`personal.sharing.resources.${resource.kind}.help`)}</p>
    <FailureNote failure={mutation.error} />
    <RecipientDirectoryStatus directory={directory} />
    <ContextQueryView connectionId={target.connectionId} query={query}>{(document) => <ResourceGrantEditor directoryReady={directory.isSuccess} key={JSON.stringify([target, resource])} resource={resource} recipientLabels={recipientLabels} recipients={recipients} document={document} saving={mutation.isPending} onChange={(grants) => mutation.mutateAsync({ document, grants })} />}</ContextQueryView>
  </ProductSection>;
}

function RecipientDirectoryStatus({ directory }: { directory: UseQueryResult<DashboardWorkspaceDirectoryViewOutput> }) {
  return <>
    {directory.isPending ? <LoadingIndicator label={t("app.router.pendingLabel")} /> : directory.isError ? <FailureNote failure={directory.error} /> : null}
    {directory.data?.items.some((item) => item.availability !== "available") ? <p role="status">{t("personal.sharing.unavailableRecipients")}</p> : null}
  </>;
}

function ResourceGrantEditor({ directoryReady, resource: selection, recipients, recipientLabels, document, saving, onChange }: { directoryReady: boolean; resource: ResourceAccessSelection; recipients: { value: string; label: string }[]; recipientLabels: { value: string; label: string }[]; document: DashboardContextResourceGrantsViewOutput; saving: boolean; onChange: (grants: ContextResourceGrantOutput[]) => Promise<void> }) {
  const resource = selection.kind;
  const exportId = selection.kind === "export" ? selection.export.export_id : null;
  const matches = (grant: ContextResourceGrantOutput) => grant.resource === resource && grant.export_id === exportId;
  const grants = document.resource_grants.filter(matches);
  const [audience, setAudience] = useState<"context" | "all_contexts">("context");
  const [grantee, setGrantee] = useState("");
  const [access, setAccess] = useState<"read_only" | "read_write">("read_only");
  const [extent, setExtent] = useState<ContextResourceGrantOutput["extent"]>("node");
  const readOnly = document.read_only || saving;
  const valid = (audience === "all_contexts" || (directoryReady && recipients.some((recipient) => recipient.value === grantee))) && (resource !== "export" || exportId !== null);
  return <div className="context-resource-grants">
    {grants.length === 0 ? <p>{t("personal.sharing.empty")}</p> : grants.map((grant) => <Row gap="loose" className="context-resource-grant-row" key={JSON.stringify(grant)}><div><strong>{t(`personal.sharing.${grant.resource}`)}</strong><span>{grant.audience === "all_contexts" ? t("personal.sharing.allContexts") : recipientLabels.find((recipient) => recipient.value === grant.grantee_context_id)?.label ?? t("personal.unavailable")}</span><span>{t(`personal.sharing.${grant.access}`)}</span>{resource === "context" ? <span>{t(`personal.sharing.${grant.extent}`)}</span> : null}{grant.grantee_context_id === null && grant.export_id === null ? null : <details><summary>{t("personal.sharing.identifiers")}</summary>{grant.grantee_context_id === null ? null : <code>{grant.grantee_context_id}</code>}{grant.export_id === null ? null : <code>{grant.export_id}</code>}</details>}</div><Button variant="ghost" size="sm" disabled={readOnly} onClick={() => { void onChange(document.resource_grants.filter((existing) => existing !== grant)).catch(() => undefined); }}>{t("personal.sharing.revoke")}</Button></Row>)}
    {directoryReady ? <Grid as="form" columns="implicit" gap="loose" className="context-resource-grant-form" onSubmit={(event) => { event.preventDefault(); if (!valid || readOnly) return; const grant: ContextResourceGrantOutput = { resource, audience, grantee_context_id: audience === "context" ? grantee.trim() : null, export_id: exportId, extent: resource === "context" ? extent : "node", access: resource === "export" ? "read_only" : access }; if (document.resource_grants.some((existing) => existing.resource === grant.resource && existing.export_id === grant.export_id && existing.audience === grant.audience && existing.grantee_context_id === grant.grantee_context_id && existing.access === grant.access && existing.extent === grant.extent)) return; void onChange([...document.resource_grants, grant]).catch(() => undefined); }}>
      <Select placeholder={t("personal.sharing.audience")} emptyOptionsMessage={t("personal.sharing.empty")} label={t("personal.sharing.audience")} disabled={readOnly} value={audience} onChange={setAudience} options={[{ value: "context", label: t("personal.sharing.oneContext") }, { value: "all_contexts", label: t("personal.sharing.allContexts") }]} />
      {audience === "context" ? <Select label={t("personal.sharing.grantee")} placeholder={t("personal.sharing.grantee")} emptyOptionsMessage={t("personal.sharing.noRecipients")} disabled={readOnly || !directoryReady} value={grantee} onChange={setGrantee} options={recipients} /> : null}
      {resource === "export" ? <p>{t("personal.sharing.read_only")}</p> : <Select placeholder={t("personal.sharing.access")} emptyOptionsMessage={t("personal.sharing.empty")} label={t("personal.sharing.access")} disabled={readOnly} value={access} onChange={setAccess} options={[{ value: "read_only", label: t("personal.sharing.read_only") }, { value: "read_write", label: t("personal.sharing.read_write") }]} />}
      {resource === "context" ? <><Select disabled={readOnly} placeholder={t("personal.sharing.extent")} emptyOptionsMessage={t("personal.sharing.empty")} label={t("personal.sharing.extent")} value={extent} onChange={setExtent} options={[{ value: "node", label: t("personal.sharing.node") }, { value: "subtree", label: t("personal.sharing.subtree") }]} /><p>{t("personal.sharing.extentHelp")}</p></> : null}
      <Button type="submit" variant="secondary" disabled={readOnly || !valid}>{t("personal.sharing.add")}</Button>
    </Grid> : null}
  </div>;
}
