import { Grid, Row } from "@/primitives/StyleUtilities";
import { createContext, useContext, type ReactNode } from "react";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";
import type { UseQueryResult } from "@tanstack/react-query";
import { t } from "@/infra/i18n/t";
import { FailureEvidence, FailureNote, FailureRequestId, failureDiagnosticText, failureScope, failureStatement } from "@/infra/platform/failurePresentation";
import { ApiError } from "@/infra/platform/apiError";
import { ConnectionError } from "@/infra/platform/apiClient";
import { CodeBlock } from "@/primitives/CodeBlock";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { useContextTitle } from "./contextQueries";
import { Button } from "@/primitives/Button";
import { LoadingState } from "@/primitives/DashboardLayout";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { useHeldRead } from "@/infra/query/heldRead";

import { ContextUnavailableCause, unavailableOwner, type UnavailableOwner } from "./ContextUnavailableCause";

export function SourceUnavailable() {
  return <p role="status">{t("personal.unavailable")}</p>;
}

export const PresentedFailureScope = createContext<string | null>(null);
const ReportedReadFailures = createContext<readonly FailedRead[]>([]);
export const useReportedReadFailures = () => useContext(ReportedReadFailures);

export function RetryableFailure({ failure, onRetry, retained = false, retrying = false, aggregate = false, connectionId }: { connectionId: string | null; failure: unknown; aggregate?: boolean; onRetry: () => void; retained?: boolean; retrying?: boolean }) {
  const presented = useContext(PresentedFailureScope);
  if (presented !== null && presented === failureScope(failure)) return null;
  const owner = unavailableOwner(failure);
  // A typed cause is the statement: the owner stays down whatever is
  // retried, so neither the backend's sentence nor a retry is offered.
  if (connectionId !== null && owner !== null) return <Grid columns="implicit" gap="tight" className="failure-note failure-note--scoped" role="alert">
    <ContextUnavailableCause connectionId={connectionId} contextId={owner.contextId} owner={owner} />
    {retained ? <p className="failure-note__context">{t("failure.retainedSnapshot")}</p> : null}
    <DisclosurePanel className="failure-note__details" summary={t("failure.diagnosticDetails")}><FailureRequestId failure={failure} /></DisclosurePanel>
  </Grid>;
  return <FailureNote className="failure-note--scoped" failure={failure} aggregate={aggregate}>
    {retained ? <p className="failure-note__context">{t("failure.retainedSnapshot")}</p> : null}
    <div className="failure-note__action"><Button variant="secondary" size="sm" disabled={retrying} onClick={onRetry}>{t("personal.retry")}</Button></div>
  </FailureNote>;
}

export function WorkPageLoading({ title }: { title: string }) {
  const label = t("personal.loadingWorkPage", { page: title });
  return <LoadingState title={title} label={label} />;
}

export function ContextQueryView<T>({ query, children, pendingContent, unavailableContent, reportFailure = false, aggregate = false, connectionId }: { connectionId: string | null; reportFailure?: boolean; unavailableContent?: ReactNode; aggregate?: boolean; query: UseQueryResult<T>; children: (data: T) => ReactNode; pendingContent?: ReactNode }) {
  const read = useHeldRead(query);
  const inheritedReads = useContext(ReportedReadFailures);
  const inheritedScope = useContext(PresentedFailureScope);
  const scope = read.isError ? failureScope(read.error) : null;
  if (reportFailure) {
    const reads = read.isError ? [...inheritedReads, { failure: read.error, onRetry: () => { void query.refetch(); }, retrying: query.isFetching }] : inheritedReads;
    return <ReportedReadFailures value={reads}>{query.data !== undefined ? children(query.data) : read.isError ? unavailableContent : pendingContent ?? <LoadingIndicator layout="block" size="lg" label={t("app.router.pendingLabel")} />}</ReportedReadFailures>;
  }
  if (query.data !== undefined) return <>
    {read.isError ? <RetryableFailure connectionId={connectionId} aggregate={aggregate} failure={read.error} retained retrying={query.isFetching} onRetry={() => { void query.refetch(); }} /> : null}
    <PresentedFailureScope value={scope ?? inheritedScope}>{children(query.data)}</PresentedFailureScope>
  </>;
  if (read.isError) return <RetryableFailure connectionId={connectionId} aggregate={aggregate} failure={read.error} retrying={query.isFetching} onRetry={() => { void query.refetch(); }} />;
  if (read.isPending) return pendingContent ?? <LoadingIndicator layout="block" size="lg" label={t("app.router.pendingLabel")} />;
  return query.data === undefined ? null : children(query.data);
}


export type FailedRead = { failure: unknown; onRetry: () => void; retrying?: boolean };
export type UnavailableSource = Pick<DashboardContextDirectoryItemViewOutput, "context_id" | "title" | "unavailable_reason"> & Partial<Pick<DashboardContextDirectoryItemViewOutput, "unavailable_context_id" | "unavailable_cause" | "unavailable_failure" | "unavailable_plugins">>;

type AvailabilitySource = { contextId: string | null; title: string; owner: UnavailableOwner | null; sources: UnavailableSource[]; reads: FailedRead[] };

function sourceOwner(source: UnavailableSource): UnavailableOwner | null {
  return source.unavailable_cause == null ? null : { contextId: source.unavailable_context_id ?? source.context_id, cause: source.unavailable_cause, failure: source.unavailable_failure ?? null, plugins: source.unavailable_plugins ?? [] };
}

/** One report owns its coverage; each query keeps its own data and retry. */
export function AvailabilityNotice({ connectionId, sources = [], failures = [], unavailable = false }: { unavailable?: boolean; connectionId: string; sources?: readonly UnavailableSource[]; failures?: readonly FailedRead[] }) {
  const contextTitle = useContextTitle();
  const presented = useContext(PresentedFailureScope);
  const groups = new Map<string, AvailabilitySource>();
  for (const source of sources) {
    const key = `context:${source.context_id}`;
    if (key === presented) continue;
    const group = groups.get(key) ?? { contextId: source.context_id, title: contextTitle(connectionId, source.context_id, source.title ?? undefined), owner: null, sources: [], reads: [] };
    group.owner ??= sourceOwner(source);
    if (!group.sources.some(item => item.context_id === source.context_id)) group.sources.push(source);
    groups.set(key, group);
  }
  for (const read of failures) {
    const scope = failureScope(read.failure);
    if (scope !== null && scope === presented) continue;
    const contextId = scope?.startsWith("context:") ? scope.slice("context:".length) : null;
    const key = contextId === null ? `connection:${connectionId}` : `context:${contextId}`;
    const group = groups.get(key) ?? { contextId, title: contextId === null ? t("failure.connectionDetails") : contextTitle(connectionId, contextId), owner: null, sources: [], reads: [] };
    group.owner ??= unavailableOwner(read.failure);
    const identity = (failure: unknown) => failure instanceof ApiError && failure.failure.kind === "problem" ? failure.failure.problem.request_id : failure instanceof ConnectionError ? failure.endpoint : failureDiagnosticText(failure);
    if (!group.reads.some(item => identity(item.failure) === identity(read.failure))) group.reads.push(read);
    groups.set(key, group);
  }
  if (groups.size === 0 && !unavailable) return null;
  // A typed owner failure stays down whatever is retried; other reads keep their retry.
  const retry = [...new Set(failures.filter(read => unavailableOwner(read.failure) === null).map(read => read.onRetry))];
  const disconnected = failures.find(read => read.failure instanceof ConnectionError);
  return <Grid as="aside" columns="implicit" gap="tight-normal" className="perdura-text-supporting availability-notice" role="status">
    <Row wrap="wrap" className="availability-notice-copy"><p>{disconnected === undefined ? t("personal.briefing.coverageNotice") : failureStatement(disconnected.failure, true)}</p><p className="availability-notice-sources">{[...groups.values()].flatMap(group => group.contextId === null || group.owner !== null ? [] : [group.title]).join(" · ")}</p>
      {[...groups.values()].flatMap(group => group.contextId === null || group.owner === null ? [] : [<ContextUnavailableCause key={group.contextId} connectionId={connectionId} contextId={group.contextId} owner={group.owner} />])}</Row>
    {retry.length === 0 ? null : <Button variant="link" size="sm" disabled={failures.some(read => read.retrying)} onClick={() => retry.forEach(retryRead => retryRead())}>{t("personal.retry")}</Button>}
    {groups.size === 0 ? null : <DisclosurePanel className="availability-notice-details failure-note__details" summary={t("failure.diagnosticDetails")}>
      {[...groups].map(([key, group]) => <section className="availability-source" key={key}><h3>{group.title}</h3>
        {group.contextId === null ? null : <CodeBlock code={JSON.stringify(group.owner === null ? { context_id: group.contextId, reasons: [...new Set(group.sources.flatMap(source => source.unavailable_reason == null ? [] : [source.unavailable_reason]))] } : { context_id: group.owner.contextId, cause: group.owner.cause, ...(group.owner.failure === null ? {} : { failure: group.owner.failure }), ...(group.owner.plugins.length === 0 ? {} : { plugins: group.owner.plugins }) }, null, 2)} language="json" />}
        {group.reads.map((read, index) => <div className="availability-read" key={index}>{group.owner !== null && unavailableOwner(read.failure) !== null ? <FailureRequestId failure={read.failure} /> : <><p>{failureStatement(read.failure, true)}</p><FailureEvidence failure={read.failure} /></>}</div>)}
      </section>)}
    </DisclosurePanel>}
  </Grid>;
}
