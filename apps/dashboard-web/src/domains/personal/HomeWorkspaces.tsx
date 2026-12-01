import { useId, useState, type ReactNode } from "react";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { formatInterval } from "@/domains/events/eventsFormat";
import type { DashboardAttentionViewOutput, DashboardContextContinuationViewOutput, DashboardContextDirectoryItemViewOutput, DashboardContextRequestViewOutput, DashboardHomeWorkspaceOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { approvalTitle } from "@/infra/i18n/systemLabels";
import { Button } from "@/primitives/Button";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { DetailActionRow, FilterToolbar, PageHeader, RowList, SectionHeading } from "@/primitives/DashboardLayout";
import { SearchField } from "@/primitives/SearchField";
import { StatusDot, type StatusTone } from "@/primitives/StatusDot";
import { SectionEmptyNote } from "@/primitives/SectionEmptyNote";
import { Cluster, Grid, Inline, Text } from "@/primitives/StyleUtilities";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { ActivityParts } from "./activityLine";
import { presentedDirectoryStatus, presentedStatusTone } from "./AgentStatusLine";
import { AvailabilityNotice, type FailedRead } from "./ContextQueryView";
import { viewWorkspaceTitle } from "./contextQueries";
import { jobRecord } from "./jobRecord";
import { PendingDecision } from "./PendingDecision";
import { PendingDecisionPager } from "./PendingDecisionPager";
import { DenseWorkRow, WorkRowLabels } from "./ReceiptDirectory";
import { latestReceiptResults, receiptRowParts, receiptTime, workCost } from "./receiptModel";
import { formatSpanTotal } from "@/primitives/span";

type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;
type Workspace = DashboardContextDirectoryItemViewOutput;
const filters = ["all", "waitingOnYou", "inProgress", "unread"] as const;
type WorkspaceFilter = (typeof filters)[number];
const previewRows = 5;

function HomeBlock({ block, rows, preview = false }: {
  block: "waiting" | "working" | "paused" | "next" | "idle";
  rows: readonly ReactNode[];
  preview?: boolean;
}) {
  const id = useId();
  const listId = useId();
  const [expanded, setExpanded] = useState(false);
  if (rows.length === 0) return null;
  return <Grid as="section" columns="implicit" gap="tight" className="home-block" data-home-block={block} aria-labelledby={id}>
    <SectionHeading title={t(`personal.homeNow.blocks.${block}`)} metadata={rows.length} headingId={id} />
    <div id={listId}><RowList layout="divided">{preview && !expanded ? rows.slice(0, previewRows) : rows}</RowList></div>
    {preview && rows.length > previewRows ? <div>
      <Button variant="link" size="sm" aria-controls={listId} aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>
        {expanded ? t("personal.homeNow.showLess") : t("personal.homeNow.showAll", { count: rows.length })}
      </Button>
    </div> : null}
  </Grid>;
}

function WorkspaceName({ title, tone }: { title: string; tone: StatusTone }) {
  return <Inline as="span" align="center" gap="normal"><StatusDot tone={tone} />{title}</Inline>;
}

function WaitingRow({ title, connectionId, requests, expanded, onToggle, onOpen }: {
  title: string; connectionId: string; requests: readonly DashboardContextRequestViewOutput[]; expanded: boolean; onToggle: () => void; onOpen: () => void;
}) {
  const id = useId();
  const request = requests[0];
  return <li>
    <Cluster className="home-waiting-row" gap="tight" justify="space-between">
      <Grid columns="single" gap="tight" className="subject-row-copy">
        <Button variant="link" onClick={onOpen}><strong><WorkspaceName title={title} tone="attention" /></strong></Button>
        {expanded ? null : <Text role="metadata">{approvalTitle(request.title, request.permissions)}</Text>}
      </Grid>
      <Button variant="link" size="sm" aria-expanded={expanded} aria-controls={id} onClick={onToggle}>
        {t(expanded ? "personal.homeNow.collapse" : "personal.homeNow.expand")}
      </Button>
    </Cluster>
    <div id={id} hidden={!expanded} className="home-decision">
      {expanded ? <PendingDecisionPager requests={requests}>{current => <PendingDecision connectionId={connectionId}
        contextId={current.context_id} channelId={current.channel_id} messageId={current.message_id} />}</PendingDecisionPager> : null}
    </div>
  </li>;
}

/** A workspace whose work stopped and waits for the person to look at it. */
function FailedRow({ title, phrase, onOpen }: { title: string; phrase: string; onOpen: () => void }) {
  return <DetailActionRow title={<WorkspaceName title={title} tone="danger" />} detail={<Text role="metadata">{phrase}</Text>} meta={null} onOpen={onOpen} />;
}

function period(source: DashboardContextContinuationViewOutput["source"]): string | null {
  if (source.kind !== "timer") return null;
  if (source.schedule === "every" && source.max_fires !== 1) return t("personal.homeNow.interval", { interval: formatInterval(source.seconds) });
  if (source.schedule !== "cron") return null;
  const daily = /^\d+ \d+ \* \* \*$/.test(source.cron_expr);
  return [daily ? t("personal.homeNow.daily") : t("personal.homeNow.cron", { expression: source.cron_expr }), source.timezone_name].filter(Boolean).join(" · ");
}

function groupByWorkspace<T extends { context_id: string }>(items: readonly T[], sources: ReadonlyMap<string, Workspace>) {
  const groups = new Map<Workspace, T[]>();
  for (const item of items) {
    const workspace = sources.get(item.context_id);
    if (workspace === undefined) continue;
    const group = groups.get(workspace);
    if (group === undefined) groups.set(workspace, [item]);
    else group.push(item);
  }
  return groups;
}

export function HomeWorkspaces({ connectionId, directory, home, attention, failures, onNavigate }: {
  connectionId: string;
  directory: readonly Workspace[];
  home: readonly DashboardHomeWorkspaceOutput[];
  attention: DashboardAttentionViewOutput | undefined;
  failures: readonly FailedRead[];
  onNavigate: Navigate;
}) {
  const [filter, setFilter] = useState<WorkspaceFilter>("all");
  const [search, setSearch] = useState("");
  const [includeArchived, setIncludeArchived] = useState(false);
  const [expanded, setExpanded] = useState<string | null | undefined>(undefined);
  const { openCenter } = useWorkspaceNavigation();
  const workspaces = directory.filter(item => item.layer === "workspace");
  const facts = new Map(home.map(item => [item.context_id, item]));
  const sources = new Map(workspaces.flatMap(item => [item.context_id, ...(item.descendant_context_ids ?? [])].map(id => [id, item] as const)));
  const requests = groupByWorkspace(attention?.pending_requests ?? [], sources);
  const submissions = groupByWorkspace(attention?.submissions ?? [], sources);
  const rows = workspaces.map(item => {
    const title = viewWorkspaceTitle(item);
    const current = facts.get(item.context_id);
    const target = { connectionId, contextId: item.context_id, runId: null };
    const pending = requests.get(item) ?? [];
    const request = pending[0];
    // The state the workspace's header and sidebar state, so its block, filter count and dot follow it.
    const status = presentedDirectoryStatus(item);
    const activity = request !== undefined ? "needs_you" : status.state;
    const delivered = latestReceiptResults(submissions.get(item) ?? []);
    const newDeliveries = delivered.filter(result => result.unseen).length;
    const results = delivered.sort((left, right) => Number(right.unseen ?? false) - Number(left.unseen ?? false) || right.committed_at - left.committed_at).slice(0, 3);
    const priority = activity === "needs_you" ? 0 : activity === "failed" ? 1 : activity === "working" ? 2 : activity === "waiting" ? 3 : newDeliveries > 0 ? 4 : 5;
    const timer = item.lifecycle !== "closed" && item.next_timer_fire_at != null ? formatAbsoluteInstant(item.next_timer_fire_at) : null;
    const phrase = item.availability === "unavailable" ? t("personal.agentStatus.unavailable")
      : request !== undefined ? [t(request.permissions.length === 0 ? "personal.receipt.awaitingAnswer" : "personal.receipt.awaitingApproval"), approvalTitle(request.title, request.permissions)].join(" · ")
      : activity === "failed" ? status.label
      : activity === "working" && current?.work != null ? [t("personal.agentLine.working"), current.work.goal].join(" · ")
      : (activity === "waiting" || activity === "idle") && timer !== null && item.firings_held_until == null ? t("personal.waitingForTimerAt", { at: timer })
      : activity === "waiting" && current?.work != null ? [status.label, current.work.goal].join(" · ")
      : activity === "idle" && results.length > 0 ? [t("personal.receiptDirectory.states.delivered"), formatAbsoluteInstant(results[0].committed_at)].join(" · ")
      : status.label;
    const unread = item.first_unread;
    return {
      item, title, target, activity, priority, results, newDeliveries, phrase, current, pending, status,
      open: () => unread == null ? onNavigate(target, "progress") : onNavigate(target, "conversation", { kind: "channel", channelId: unread.channel_id, firstUnread: true }),
    };
  }).sort((left, right) => left.priority - right.priority || left.title.localeCompare(right.title));
  type WorkspaceRow = (typeof rows)[number];
  const searchText = search.trim().toLocaleLowerCase();
  const searching = searchText !== "";
  const matching = rows.filter(row => (row.item.lifecycle !== "closed" || searching && includeArchived) && row.title.toLocaleLowerCase().includes(searchText));
  // Each filter counts exactly the rows of the block it names, so a row's block, count and dot follow one state.
  const inProgress = (row: WorkspaceRow) => row.activity === "working" || row.activity === "waiting";
  const match = (row: WorkspaceRow, selected: WorkspaceFilter) => selected === "all"
    || selected === "waitingOnYou" && (row.activity === "needs_you" || row.activity === "failed")
    || selected === "inProgress" && inProgress(row)
    || selected === "unread" && ((row.item.unread_count ?? 0) > 0 || row.newDeliveries > 0);
  const visible = matching.filter(row => match(row, filter));
  const active = rows.filter(row => row.item.lifecycle !== "closed");
  const waiting = active.filter(row => row.pending.length > 0).sort((left, right) => left.pending[0].asked_at - right.pending[0].asked_at);
  // A workspace whose work failed waits for the person too: Try again, or a look at what stopped it.
  const failed = active.filter(row => row.pending.length === 0 && row.activity === "failed");
  const waitingIds = new Set([...waiting, ...failed].map(row => row.item.context_id));
  const working = active.filter(row => !waitingIds.has(row.item.context_id) && inProgress(row));
  const workingIds = new Set(working.map(row => row.item.context_id));
  const paused = active.filter(row => !waitingIds.has(row.item.context_id) && !workingIds.has(row.item.context_id) && row.activity === "paused");
  const pausedIds = new Set(paused.map(row => row.item.context_id));
  const idle = active.filter(row => !waitingIds.has(row.item.context_id) && !workingIds.has(row.item.context_id) && !pausedIds.has(row.item.context_id))
    .sort((left, right) => (right.current?.updated_at ?? right.item.created_at ?? 0) - (left.current?.updated_at ?? left.item.created_at ?? 0));
  // Held firings admit no work until the person acts, so they have no next time to list.
  const triggers = active.filter(row => row.item.firings_held_until == null).flatMap(row => (row.current?.triggers ?? []).flatMap(trigger => trigger.next_fire_at == null ? [] : [{ row, trigger, at: trigger.next_fire_at }]))
    .sort((left, right) => left.at - right.at);
  const expandedId = expanded === null || waitingIds.has(expanded ?? "") ? expanded : waiting[0]?.item.context_id;
  const unreadDeliveries = rows.reduce((sum, row) => sum + row.newDeliveries, 0);
  const resultsMode = searching || filter !== "all";

  return <Grid columns="implicit" gap="page" className="home-workspaces">
    <PageHeader title={t("personal.homeNow.title")}>{unreadDeliveries === 0 ? null :
      <Button variant="link" size="sm" className="home-deliveries" onClick={() => openCenter("receipts", "push", { receiptDates: "all" })}>
        {t("personal.homeNow.deliveries", { count: unreadDeliveries })}
      </Button>}</PageHeader>
    <AvailabilityNotice connectionId={connectionId} failures={failures} sources={workspaces.filter(item => item.availability === "unavailable")} />
    <FilterToolbar label={t("personal.homeNow.search")} search={
      <SearchField ariaLabel={t("personal.homeNow.search")} placeholder={t("personal.homeNow.search")} value={search} onChange={event => setSearch(event.target.value)} onClear={() => setSearch("")} clearAriaLabel={t("personal.resultsPage.clearSearch")} />
    }>
      <Cluster role="group" gap="tight" aria-label={t("personal.homeNow.filterStates")}>
        {filters.map(state => <Button key={state} variant="chip" size="sm" aria-pressed={filter === state} onClick={() => setFilter(state)}>{t(`personal.receiptDirectory.states.${state}`)} {matching.filter(row => match(row, state)).length}</Button>)}
      </Cluster>
      {searching ? <Inline as="label" align="center" gap="normal" className="perdura-text-metadata"><CheckboxControl checked={includeArchived} onChange={event => setIncludeArchived(event.target.checked)} /><span>{t("personal.resultsPage.includeArchived")}</span></Inline> : null}
    </FilterToolbar>
    {resultsMode ? visible.length === 0 ? <SectionEmptyNote statement={t("personal.homeNow.noMatches")} /> : <div className="receipt-directory-table">
      <WorkRowLabels name={t("personal.homeNow.workspaces")} />
      <RowList layout="divided">{visible.map(({ item, title, activity, phrase, current, results, open }) => <DenseWorkRow
        key={item.context_id} title={title} phrase={phrase} tone={presentedStatusTone(activity)}
        messages={item.unread_count ?? 0} excerpt={item.latest_unread_excerpt} elapsed={current?.totals.active_seconds}
        cost={current === undefined ? { value: "—" } : workCost(current.totals)} results={results} connectionId={connectionId} onOpen={open} />)}</RowList>
    </div> : <>
      <HomeBlock block="waiting" rows={waiting.map(row => <WaitingRow key={row.item.context_id} title={row.title}
        connectionId={connectionId} requests={row.pending} onOpen={() => onNavigate(row.target, "progress")} expanded={expandedId === row.item.context_id}
        onToggle={() => setExpanded(expandedId === row.item.context_id ? null : row.item.context_id)} />).concat(
        failed.map(row => <FailedRow key={row.item.context_id} title={row.title} phrase={row.phrase} onOpen={() => onNavigate(row.target, "progress")} />))} />
      <HomeBlock block="working" rows={working.map(row => {
        const work = row.current?.work;
        const latest = work == null ? undefined : jobRecord(work.activity ?? [], () => null, work.step_counts).at(-1);
        return <DetailActionRow key={row.item.context_id} title={<WorkspaceName title={row.title} tone={presentedStatusTone(row.activity)} />} meta={null} onOpen={row.open} detail={<>
          {work == null ? <Text role="metadata">{row.phrase}</Text> : <Text>{work.goal}</Text>}
          {latest === undefined || latest.kind === "hidden" ? null : <Text role="metadata" className="home-activity">
            <time dateTime={new Date(latest.at * 1000).toISOString()}>{receiptTime(latest.at)}</time>
            <ActivityParts parts={receiptRowParts(latest, { stopCause: null }, true)} />
          </Text>}
        </>} />;
      })} />
      <HomeBlock block="paused" rows={paused.map(row => <DetailActionRow key={row.item.context_id} title={<WorkspaceName title={row.title} tone="wait" />}
        detail={<Text role="metadata">{row.status.label}</Text>} meta={null} onOpen={row.open} />)} />
      <HomeBlock block="next" preview rows={triggers.map(({ row, trigger, at }) => <DetailActionRow
        key={JSON.stringify([row.item.context_id, trigger.event_id, trigger.source_message_id])} title={<WorkspaceName title={row.title} tone="wait" />}
        detail={<Text role="metadata"><time dateTime={new Date(at * 1000).toISOString()}>{formatAbsoluteInstant(at)}</time>{[period(trigger.source)].filter(Boolean).map(value => ` · ${value}`)}</Text>}
        meta={null} onOpen={() => onNavigate(row.target, "triggers")} />)} />
      <HomeBlock block="idle" preview rows={idle.map(row => <DetailActionRow key={row.item.context_id} title={<WorkspaceName title={row.title} tone="neutral" />}
        detail={row.item.firings_held_until != null ? <Text role="metadata">{row.status.label}</Text> : row.current?.updated_at == null ? null : <Text role="metadata">{t("personal.homeNow.updated", { at: formatAbsoluteInstant(row.current.updated_at) })}</Text>}
        meta={row.current === undefined ? null : <>{formatSpanTotal(row.current.totals.active_seconds)}<br />{workCost(row.current.totals).value}</>} onOpen={row.open} />)} />
    </>}
  </Grid>;
}
