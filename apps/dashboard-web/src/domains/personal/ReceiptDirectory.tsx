import { useState, type ReactNode } from "react";
import { Receipt } from "@phosphor-icons/react";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import type { DashboardContextContinuationViewOutput, DashboardContextResultViewOutput, DashboardContextSummaryViewOutput, DashboardReceiptRowOutput, DashboardRunSummaryViewOutput } from "@/generated/ui/schemas";
import { approvalTitle } from "@/infra/i18n/systemLabels";
import { t } from "@/infra/i18n/t";
import { useConnectionApi } from "@/app/useConnectionApi";
import { plainMessagePreview } from "@/primitives/MarkdownBlock";
import { useMarkSeen } from "./useMarkSeen";
import { Button } from "@/primitives/Button";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { FilterToolbar, RowList } from "@/primitives/DashboardLayout";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SearchField } from "@/primitives/SearchField";
import { SectionEmptyNote } from "@/primitives/SectionEmptyNote";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { StatusDot, type StatusTone } from "@/primitives/StatusDot";
import { Cluster, Inline } from "@/primitives/StyleUtilities";
import { hint, whenTruncated } from "@/primitives/tooltip";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { ResourceAttachment } from "@/domains/files/ResourceAttachment";
import { recordedWait } from "./pageStatus";
import { latestReceiptResults, outcomeLabel, workCost, type OutcomeKind } from "./receiptModel";
import { formatSpanTotal } from "@/primitives/span";
import { failureCause } from "./runFailure";

type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;
type WorkspaceGroup = Readonly<{ id: string; title: string }>;
export type WorkListOrder = "attention" | "workspace" | "recent";
export type WorkListEntry = Readonly<{
  row: DashboardReceiptRowOutput;
  title: string;
  workspace?: WorkspaceGroup;
  conditions?: readonly DashboardContextContinuationViewOutput[];
}>;
/** What a Context's Agent did that no Work item owns, such as Personal answering a request itself. */
export type ConversationEntry = Readonly<{
  kind: "conversation";
  contextId: string;
  summary: DashboardContextSummaryViewOutput;
  title: string;
  workspace?: WorkspaceGroup;
  /** The failed work of this Context that no Work item owns: the person is shown it here. */
  failedRun?: DashboardRunSummaryViewOutput;
}>;
export type ListEntry = WorkListEntry | ConversationEntry;

function isConversation(entry: ListEntry): entry is ConversationEntry {
  return "kind" in entry;
}

const filters = ["all", "unread", "inProgress", "waitingOnYou", "delivered", "notFinished"] as const;
type Filter = (typeof filters)[number];
const stateFilter: Readonly<Record<OutcomeKind, Filter>> = {
  running: "inProgress", waiting: "inProgress", needs_you: "waitingOnYou", delivered: "delivered", not_finished: "notFinished",
};
const stateTone: Readonly<Record<OutcomeKind, StatusTone>> = {
  running: "active", waiting: "wait", needs_you: "attention", delivered: "done", not_finished: "neutral",
};
const stateOrder: Readonly<Record<OutcomeKind, number>> = {
  needs_you: 0, running: 1, waiting: 2, delivered: 2, not_finished: 2,
};

export function receiptEntries(page: { title: string; items: readonly DashboardReceiptRowOutput[]; continuation_conditions?: readonly DashboardContextContinuationViewOutput[] }, workspace?: WorkspaceGroup): WorkListEntry[] {
  return page.items.map(row => ({
    row,
    title: row.goal,
    workspace,
    conditions: page.continuation_conditions,
  }));
}

function measured(summary: DashboardContextSummaryViewOutput): boolean {
  return summary.step_count > 0 || summary.active_seconds > 0;
}

/**
 * Every row a receipt page counts: its Work items, then what no Work item owns.
 * `failed` is the Context's failed work the person is shown; a Work item that
 * stopped with it states it, otherwise the conversation row does.
 */
export function listEntries(page: { context_id: string; title: string; items: readonly DashboardReceiptRowOutput[]; unattributed: DashboardContextSummaryViewOutput; continuation_conditions?: readonly DashboardContextContinuationViewOutput[] }, workspace?: WorkspaceGroup, failed?: DashboardRunSummaryViewOutput | null): ListEntry[] {
  const failedRun = failed == null || page.items.some(row => row.latest_run?.run_id === failed.run_id) ? undefined : failed;
  const conversation: ConversationEntry[] = measured(page.unattributed) || failedRun !== undefined
    ? [{ kind: "conversation", contextId: page.context_id, summary: page.unattributed, title: t("personal.receiptDirectory.conversation"), workspace, failedRun }]
    : [];
  return [...receiptEntries(page, workspace), ...conversation];
}

export function workListState({ row, conditions = [] }: WorkListEntry): { label: string; detail?: string; tone: StatusTone } {
  const tone = stateTone[row.outcome];
  const label = outcomeLabel(row.outcome);
  const request = row.pending_requests?.[0];
  if (row.outcome === "needs_you" && request !== undefined) return {
    label: t(request.permissions.length === 0 ? "personal.receipt.awaitingAnswer" : "personal.receipt.awaitingApproval"),
    detail: approvalTitle(request.title, request.permissions),
    tone,
  };
  if (row.outcome === "waiting") {
    const wait = recordedWait({ continuation_conditions: conditions, work_items: [] }, { wait: row.wait ?? null });
    if (wait.timerPhrase !== null) return { label: wait.timerPhrase, tone };
    const detail = wait.subject ?? (wait.kind === null ? undefined : t(`personal.planState.wait.${wait.kind}`));
    return { label, detail: [detail, wait.deadlineAt === null ? undefined : t("personal.waitingUntil", { at: formatAbsoluteInstant(wait.deadlineAt) })].filter(Boolean).join(" · "), tone };
  }
  if (row.outcome === "delivered") return { label, detail: row.summary.outcome_at == null ? undefined : formatAbsoluteInstant(row.summary.outcome_at), tone };
  if (row.outcome === "not_finished") {
    if (row.latest_run?.phase === "failed") return { label, detail: row.cancellation_note ?? failureCause(row.latest_run), tone: "danger" };
    if (row.phase === "ready") return { label: t("personal.workState.noJob"), tone };
    return { label, detail: row.cancellation_note ?? (row.latest_run?.phase === "cancelled" ? t("personal.receipt.why.stopped") : undefined), tone };
  }
  return { label, tone };
}

export function ResultLinks({ results, connectionId }: { results: readonly DashboardContextResultViewOutput[]; connectionId: string }) {
  const { api } = useConnectionApi(connectionId);
  const markSeen = useMarkSeen(api, connectionId);
  const versions = latestReceiptResults(results);
  if (versions.length === 0) return null;
  return <Cluster gap="tight-normal" className="receipt-directory-results">{versions.flatMap(result => result.resources.map(resource => {
    const subject = result.series_id ?? result.work_item_id;
    return <ResourceAttachment key={JSON.stringify([result.context_id, result.result_id, resource.resource_id])} connectionId={connectionId} contextId={result.context_id} resourceId={resource.resource_id} name={resource.name} chip
      unreadLabel={result.unseen ? t("personal.receiptDirectory.unreadDelivery") : undefined}
      onOpened={subject == null ? undefined : () => markSeen(result.context_id, "result", subject, result.version)} />;
  }))}</Cluster>;
}

export function hasUnreadDelivery(results: readonly DashboardContextResultViewOutput[]) {
  return latestReceiptResults(results).some(result => result.unseen);
}

export function DenseWorkRow({ title, phrase, tone, elapsed, cost, messages = 0, excerpt, results, connectionId, onOpen }: {
  title: string;
  phrase: string;
  tone: StatusTone;
  elapsed: number | null | undefined;
  cost: ReturnType<typeof workCost>;
  messages?: number;
  excerpt?: string | null;
  results: readonly DashboardContextResultViewOutput[];
  connectionId: string;
  onOpen: () => void;
}) {
  const preview = excerpt == null ? "" : plainMessagePreview(excerpt);
  const time = <><span className="sr-only">{t("personal.receipt.total.activeTime")} </span>{elapsed == null ? "—" : formatSpanTotal(elapsed)}</>;
  const spend = <><span className="sr-only">{t("personal.receipt.total.cost")} </span>{cost.value}{cost.secondLine === undefined ? null : <span className="sr-only"> {cost.secondLine}</span>}</>;
  // A narrow list has no figure columns: the row states its figures on its
  // state line instead, and only one of the two placements is displayed.
  return <li className="receipt-directory-entry">
    <div className="receipt-directory-main">
      <Button className="receipt-directory-row" variant="row" onClick={onOpen}>
        <Inline as="span" align="center" gap="tight" className="receipt-directory-title">
          <StatusDot tone={tone} />
          <strong className="wa-text-truncate" {...whenTruncated()}>{title}</strong>
        </Inline>
        <span className="receipt-directory-facts">
          <span className="receipt-directory-state wa-text-truncate" data-tone={tone} {...whenTruncated()}>{phrase}</span>
          <span className="receipt-directory-figures">
            <span className="receipt-directory-figure">{time}</span>
            <span className="receipt-directory-figure" {...hint(cost.secondLine)}>{spend}</span>
          </span>
        </span>
        {messages === 0 ? null : <Inline as="span" align="center" gap="tight" className="receipt-directory-messages">
          <i className="unread-dot" aria-hidden="true" />
          <span className="wa-text-truncate" {...whenTruncated()}>{t("personal.receiptDirectory.unreadMessages", { count: messages })}{preview === "" ? null : ` · ${preview}`}</span>
        </Inline>}
      </Button>
      {results.length === 0 ? null : <ResultLinks results={results} connectionId={connectionId} />}
    </div>
    <span className="receipt-directory-number">{time}</span>
    <span className="receipt-directory-number" {...hint(cost.secondLine)}>{spend}</span>
  </li>;
}

function ReceiptRow({ entry, connectionId, onNavigate }: { entry: WorkListEntry; connectionId: string; onNavigate: Navigate }) {
  const { row, title } = entry;
  const { label, detail, tone } = workListState(entry);
  const counted = row.summary.step_count > 0 || row.summary.active_seconds > 0 || (row.summary.cost ?? 0) > 0;
  return <DenseWorkRow title={title} phrase={detail ? `${label} · ${detail}` : label} tone={tone}
    elapsed={counted ? row.summary.active_seconds : null} cost={counted ? workCost(row.summary) : { value: "—" }} messages={row.unread_message_count} excerpt={row.latest_unread_excerpt}
    results={row.results} connectionId={connectionId}
    onOpen={() => onNavigate({ connectionId, contextId: row.context_id, runId: null }, "progress", { kind: "receipt", workItemId: row.work_item_id })} />;
}

function ConversationRow({ entry, connectionId, onNavigate }: { entry: ConversationEntry; connectionId: string; onNavigate: Navigate }) {
  const failed = entry.failedRun;
  return <DenseWorkRow title={entry.title} tone={failed === undefined ? "neutral" : "danger"}
    phrase={failed === undefined ? t("personal.receiptDirectory.conversationDetail") : `${outcomeLabel("not_finished")} · ${failureCause(failed)}`}
    elapsed={entry.summary.active_seconds} cost={workCost(entry.summary)} results={[]} connectionId={connectionId}
    onOpen={() => onNavigate({ connectionId, contextId: entry.contextId, runId: null }, "conversation")} />;
}

function recency(entry: ListEntry): number {
  if (isConversation(entry)) return 0;
  const { row } = entry;
  return row.updated_at ?? row.summary.outcome_at ?? row.summary.created_at ?? 0;
}

function entryOrder(entry: ListEntry): number {
  if (isConversation(entry)) return entry.failedRun === undefined ? 3 : stateOrder.not_finished;
  return stateOrder[entry.row.outcome];
}

function entryKey(entry: ListEntry): string {
  return isConversation(entry) ? JSON.stringify([entry.contextId, "conversation"]) : JSON.stringify([entry.row.context_id, entry.row.work_item_id]);
}

function matchesFilter(item: ListEntry, filter: Filter): boolean {
  if (filter === "all") return true;
  if (isConversation(item)) return filter === "notFinished" && item.failedRun !== undefined;
  if (filter === "unread") return (item.row.unread_message_count ?? 0) > 0 || hasUnreadDelivery(item.row.results);
  return stateFilter[item.row.outcome] === filter;
}

function workspaceGroups(items: readonly ListEntry[]) {
  const groups = new Map<string, { title: string; entries: ListEntry[] }>();
  for (const item of items) {
    if (item.workspace === undefined) continue;
    const { id, title } = item.workspace;
    const group = groups.get(id);
    if (group === undefined) groups.set(id, { title, entries: [item] });
    else group.entries.push(item);
  }
  return groups;
}

export function WorkRowLabels({ name }: { name: string }) {
  return <div className="receipt-directory-labels" aria-hidden="true">
    <span>{name}</span><span>{t("personal.receipt.total.activeTime")}</span><span>{t("personal.receipt.total.cost")}</span>
  </div>;
}

function ReceiptDirectory({ items, connectionId, onNavigate, order }: {
  items: readonly ListEntry[];
  connectionId: string;
  onNavigate: Navigate;
  order: WorkListOrder;
}) {
  const byRecency = (left: ListEntry, right: ListEntry) => recency(right) - recency(left);
  const rows = (entries: readonly ListEntry[]) => <RowList layout="divided">{[...entries].sort((left, right) =>
    (order === "recent" ? 0 : entryOrder(left) - entryOrder(right)) || byRecency(left, right)
  ).map(entry => isConversation(entry)
    ? <ConversationRow key={entryKey(entry)} entry={entry} connectionId={connectionId} onNavigate={onNavigate} />
    : <ReceiptRow key={entryKey(entry)} entry={entry} connectionId={connectionId} onNavigate={onNavigate} />)}</RowList>;
  return <div className="receipt-directory-table">
    <WorkRowLabels name={t("personal.receiptDirectory.work")} />
    {order !== "workspace" ? rows(items) : [...workspaceGroups(items)].map(([id, group]) =>
      <DisclosurePanel className="receipt-workspace-group" key={id} defaultOpen summary={<>
        <h2>{group.title}</h2><span>{t("personal.receiptDirectory.workspaceCount", { count: group.entries.length })}</span>
      </>}>{rows(group.entries)}</DisclosurePanel>)}
  </div>;
}

type WorkListEmpty = {
  kind: "instance" | "period" | "filtered" | null;
  onHome: () => void;
  onAllDates: () => void;
  onClearFilters: () => void;
};

export function WorkList({ items, connectionId, onNavigate, children, filterEnd, loading = false, order = "attention", empty }: {
  items: readonly ListEntry[];
  connectionId: string;
  onNavigate: Navigate;
  children?: ReactNode;
  filterEnd?: ReactNode;
  loading?: boolean;
  order?: WorkListOrder;
  empty?: WorkListEmpty;
}) {
  const [filter, setFilter] = useState<Filter>("all");
  const [query, setQuery] = useState("");
  const needle = query.trim().toLocaleLowerCase();
  const matching = items.filter(item => [
    item.title, item.workspace?.title ?? "",
    ...isConversation(item) ? [] : [item.row.goal, ...item.row.results.flatMap(result => [result.title, ...result.resources.map(resource => resource.name)])],
  ].some(text => text.toLocaleLowerCase().includes(needle)));
  const visible = matching.filter(item => matchesFilter(item, filter));
  const emptyKind = items.length > 0 ? "filtered" : empty?.kind;
  const clearFilters = () => {
    setQuery("");
    setFilter("all");
    empty?.onClearFilters();
  };
  const emptyAction = emptyKind === "instance" ? empty?.onHome : emptyKind === "period" ? empty?.onAllDates : clearFilters;
  return <>
    <FilterToolbar className="results-filter-toolbar" label={t("personal.receiptDirectory.search")} search={
      <SearchField ariaLabel={t("personal.receiptDirectory.search")} placeholder={t("personal.receiptDirectory.searchPlaceholder")} value={query} onChange={event => setQuery(event.target.value)} onClear={() => setQuery("")} clearAriaLabel={t("personal.resultsPage.clearSearch")} />
    }>{children}</FilterToolbar>
    <Cluster gap="tight" align="center" className="receipt-filter-row"><Cluster role="group" gap="tight" aria-label={t("personal.receiptDirectory.filterStates")}>
      {filters.map(state => <Button key={state} variant="chip" size="sm" aria-pressed={filter === state} onClick={() => setFilter(state)}>
        {t(`personal.receiptDirectory.states.${state}`)} {matching.filter(item => matchesFilter(item, state)).length}
      </Button>)}
    </Cluster>{filterEnd}</Cluster>
    {loading && items.length === 0 ? <LoadingIndicator layout="block" label={t("app.router.pendingLabel")} />
      : visible.length > 0 ? <ReceiptDirectory items={visible} connectionId={connectionId} onNavigate={onNavigate} order={order} />
      : empty === undefined ? <SectionEmptyNote statement={t(filter !== "all" || needle !== "" ? "personal.receiptDirectory.noMatches" : "personal.receiptDirectory.empty")} />
      : emptyKind == null ? null : <SurfaceEmptyState icon={<Receipt size={24} />}
        title={t(`personal.receiptDirectory.emptyStates.${emptyKind}.title`)}
        body={t(`personal.receiptDirectory.emptyStates.${emptyKind}.body`)}
        action={<Button variant="secondary" size="sm" onClick={emptyAction}>{t(`personal.receiptDirectory.emptyStates.${emptyKind}.action`)}</Button>} />}
  </>;
}
