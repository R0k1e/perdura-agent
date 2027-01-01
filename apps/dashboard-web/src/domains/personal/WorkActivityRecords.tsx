import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";
import { failureCause } from "./runFailure";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { Fragment, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { ArrowUp, CaretRight, ClockCounterClockwise } from "@phosphor-icons/react";
import type { ContextFocus, ContextPage, ContextTarget, WorkHistorySelection } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import type { DashboardInferenceSummaryViewOutput, DashboardWorkActivityPageOutput } from "@/generated/ui/schemas";
import { RunningDuration } from "@/primitives/RunningDuration";
import { historyReadingKey, useHistoryReadingPosition } from "./useHistoryReadingPosition";
import { formatSpan } from "@/primitives/span";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { getLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import type { ApiClient } from "@/infra/platform/apiClient";
import { FeedList, FeedRow } from "@/primitives/DashboardLayout";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { StatusDot } from "@/primitives/StatusDot";
import { formatAbsoluteInstant, formatClockInstant } from "@/primitives/timeFormat";
import { hasRecordedWorkNote, useRecordedWorkNote } from "./RecordedWorkNote";
import { ActivityTechnicalDetails, activityIdentity, activityLine } from "./activityLine";
import { isConversationReply, type RunReturn } from "./recentActivity";
import { useContextActivity, useGlobalActivity } from "./activityQueries";
import { BriefingCalendar, briefingDate } from "./BriefingCalendar";
import { useContextDirectoryQuery, useContextRunsQuery, usePersonalContextQuery } from "./contextQueries";
import { AvailabilityNotice, RetryableFailure, SourceUnavailable } from "./ContextQueryView";
import { ANSWER_INTENTS, isLiveRun, runTone } from "./pageStatus";
import { codeRunStatusLabel } from "@/domains/workbench/format";
import { inferenceParts, type InferencePart } from "@/domains/workbench/inferenceParts";
import { hint } from "@/primitives/tooltip";

type Item = DashboardWorkActivityPageOutput["items"][number];
type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;

import { defaultHistory } from "./activityNavigation";

const TYPE_FILTERS = ["all", "work", "code_runs", "decisions", "events", "replies", "inferences"] as const satisfies readonly WorkHistorySelection["filter"][];
// Global Activity's own tab is the daily reading of the work filter, and only a workspace lists its Inferences.
const GLOBAL_TYPE_FILTERS = TYPE_FILTERS.filter(filter => filter !== "work" && filter !== "inferences");

export function openActivityDetail(item: Item, connectionId: string, onNavigate: Navigate) {
  if (item.kind === "inference_returned") {
    onNavigate({ connectionId, contextId: item.context_id, inferenceId: item.inference_id }, "records", { kind: "inference" });
    return;
  }
  const detail = item.detail;
  const owner = { connectionId, contextId: detail.context_id, inferenceId: null };
  switch (detail.kind) {
    case "code_run": onNavigate({ ...owner, inferenceId: detail.inference_id }, "records", { kind: "code_run", codeRunId: detail.code_run_id }); break;
    case "result": onNavigate(owner, "progress", { kind: "submission", submissionId: detail.result_id }); break;
    case "channel_message": onNavigate(owner, "conversation", { kind: "message", channelId: detail.channel_id, messageId: detail.message_id }); break;
    case "event_activity": onNavigate(owner, "records", { kind: "event", eventId: detail.event_id, activityId: detail.activity_id }); break;
    case "raw_message": if (item.kind === "creation") onNavigate(owner, "progress"); else if (item.kind === "work_change" && item.work_item_ids[0] !== undefined) onNavigate(owner, "progress", { kind: "work_item", workItemId: item.work_item_ids[0] }); break;
  }
}

type Entry =
  | Readonly<{ kind: "inference"; at: number; key: string; run: DashboardInferenceSummaryViewOutput; part?: InferencePart; grouped: boolean }>
  | Readonly<{ kind: "item"; at: number; key: string; item: Item }>;

/**
 * The recorded facts, newest first. An
 * Inference whose code is listed is read from that CodeRun, so it has its own
 * row only when it failed, was cancelled or ran no code, or when every
 * Inference is asked for.
 */
export function feedEntries(items: readonly Item[], runs: readonly DashboardInferenceSummaryViewOutput[] | null, loadedFrom: number | null, recordKey?: string, everyInference = false): Entry[] {
  const codeRunIds = new Set(items.flatMap((item) => item.kind === "code_run" ? [item.code_run_id] : []));
  const outcomes = new Map(items.flatMap((item) => item.kind === "code_run_outcome" ? [[item.code_run_id, item.terminal] as const] : []));
  // An Inference listed beside the facts already says how it ended.
  const listed = new Set((runs ?? []).map((run) => run.inference_id));
  const withCode = new Set(items.flatMap((item) => item.kind === "code_run" && item.inference_id != null ? [item.inference_id] : []));
  const entries: Entry[] = items.filter((item) => item.kind !== "inference_returned" || item.result_count > 0 || !listed.has(item.inference_id) && !withCode.has(item.inference_id) || activityIdentity(item) === recordKey).filter((item) => item.kind !== "code_run_outcome" || !codeRunIds.has(item.code_run_id) || activityIdentity(item) === recordKey).map((item) => ({ kind: "item", at: item.recorded_at, key: activityIdentity(item), item: item.kind === "code_run" && outcomes.has(item.code_run_id) ? { ...item, terminal: outcomes.get(item.code_run_id)! } : item }));
  const parts = inferenceParts(runs ?? []);
  const groupedIds = new Set<string>();
  for (const run of runs ?? []) {
    if (groupedIds.has(run.inference_id) || loadedFrom !== null && run.admitted_at < loadedFrom) continue;
    const part = parts.get(run.inference_id);
    if (part === undefined && !everyInference && withCode.has(run.inference_id) && run.phase !== "failed" && run.phase !== "cancelled") continue;
    // Keep the recorded day and the visible range intact. A partial group
    // still names its parts, even if the earlier ones are outside this page.
    const grouped = part !== undefined && part.members[0] === run && part.members.every(member =>
      (loadedFrom === null || member.admitted_at >= loadedFrom) && dayOf(member.admitted_at) === dayOf(run.admitted_at));
    if (grouped) for (const member of part.members) groupedIds.add(member.inference_id);
    const id = grouped ? run.first_inference_id : run.inference_id;
    entries.push({ kind: "inference", at: run.admitted_at, key: `inference:${id}`, run, part, grouped });
  }
  return entries.sort((left, right) => right.at - left.at);
}

type CodeRunItem = Extract<Item, { kind: "code_run" }>;
type ReplyEntry = Readonly<{ kind: "item"; at: number; key: string; item: RunReturn }>;

type EventFiredItem = Extract<Item, { kind: "event_fired" }>;

type ActivityFeedRow =
  | Readonly<{ kind: "entry"; at: number; key: string; entry: Entry }>
  | Readonly<{ kind: "replies"; at: number; key: string; members: readonly ReplyEntry[] }>
  | Readonly<{ kind: "firings"; at: number; key: string; event: EventFiredItem; count: number; members: readonly Entry[] }>;

function isReplyEntry(entry: Entry): entry is ReplyEntry {
  return entry.kind === "item" && isConversationReply(entry.item);
}

function firedEvent(entry: Entry): EventFiredItem | null {
  return entry.kind === "item" && entry.item.kind === "event_fired" ? entry.item : null;
}

/** What one firing of a subscription ran: its code, or the Inference it woke. */
function followsAFiring(entry: Entry): boolean {
  if (entry.kind !== "item") return false;
  const item = entry.item;
  return (item.kind === "code_run" || item.kind === "code_run_outcome") && item.origin === "subscription"
    || item.kind === "inference_returned" && (item.trigger === "schedule" || item.trigger === "file" || item.trigger === "webhook");
}

function dayOf(at: number): string {
  return new Date(at * 1000).toLocaleDateString(getLocale(), { year: "numeric", month: "long", day: "numeric" });
}

type Firings = { eventId: string; members: Entry[] };

/**
 * Fold adjacent replies within the recorded local day, and adjacent firings of
 * one subscription with what each firing ran: a subscription that fires every
 * minute would otherwise fill the feed with one row per firing.
 */
function feedRows(entries: readonly Entry[]): ActivityFeedRow[] {
  const rows: (Entry | ReplyEntry[] | Firings)[] = [];
  for (const entry of entries) {
    const open = rows.at(-1);
    const event = firedEvent(entry);
    if (isReplyEntry(entry)) {
      if (Array.isArray(open) && dayOf(open[0]!.at) === dayOf(entry.at)) open.push(entry);
      else rows.push([entry]);
    } else if (event !== null) {
      if (open !== undefined && "eventId" in open && open.eventId === event.event_id && dayOf(open.members[0]!.at) === dayOf(entry.at)) open.members.push(entry);
      else {
        // What the newest firing ran is listed before it: it joins its firing.
        const members: Entry[] = [];
        for (let last = rows.at(-1); last !== undefined && !Array.isArray(last) && !("eventId" in last) && followsAFiring(last) && dayOf(last.at) === dayOf(entry.at); last = rows.at(-1)) members.unshift(rows.pop() as Entry);
        rows.push({ eventId: event.event_id, members: [...members, entry] });
      }
    } else if (followsAFiring(entry) && open !== undefined && !Array.isArray(open) && "eventId" in open && dayOf(open.members[0]!.at) === dayOf(entry.at)) open.members.push(entry);
    else rows.push(entry);
  }
  return rows.flatMap((row): ActivityFeedRow[] => {
    if ("eventId" in row) {
      const fired = row.members.flatMap(member => { const event = firedEvent(member); return event === null ? [] : [event]; });
      if (fired.length < 2) return row.members.map(member => ({ kind: "entry", at: member.at, key: member.key, entry: member }));
      const earliest = fired.reduce((left, right) => right.recorded_at < left.recorded_at ? right : left);
      return [{ kind: "firings", at: row.members[0]!.at, key: `firings:${activityIdentity(earliest)}`, event: fired[0]!, count: fired.length, members: row.members }];
    }
    if (!Array.isArray(row)) return [{ kind: "entry", at: row.at, key: row.key, entry: row }];
    const first = row[0]!;
    if (row.length === 1) return [{ kind: "entry", at: first.at, key: first.key, entry: first }];
    const earliest = row.reduce((left, right) => right.at < left.at ? right : left);
    return [{ kind: "replies", at: first.at, key: `replies:${earliest.key}`, members: row }];
  });
}

function Clock({ at }: { at: number }) {
  return <time dateTime={new Date(at * 1000).toISOString()} {...hint(formatAbsoluteInstant(at))}>{formatClockInstant(at)}</time>;
}

function codeRunFailed(item: CodeRunItem): boolean {
  return item.terminal?.status === "failed";
}

function codeRunSeconds(item: CodeRunItem): number | null {
  return item.terminal == null ? null : Math.max(0, item.terminal.recorded_at - item.recorded_at);
}

/** A CodeRun's line end: its ending when it did not complete, otherwise how long it took. */
function codeRunEnding(item: CodeRunItem | null) {
  // The line of a damaged record already says all of it.
  if (item === null || item.terminal?.unreadable != null) return null;
  const status = item.terminal?.status;
  if (status !== undefined && status !== "succeeded") return codeRunStatusLabel(status);
  const seconds = codeRunSeconds(item);
  return seconds === null ? null : formatSpan(seconds);
}

function ownerLabel(labels: ReadonlyMap<string, string> | undefined, contextId: string | null) {
  if (labels === undefined) return undefined;
  return contextId === null ? null : labels.get(contextId) ?? t("personal.unknownWorkSource");
}

function DetailCaret({ open }: { open?: boolean }) {
  return <><span className="sr-only"> {t("personal.activityDetail.technical")}</span><CaretRight className="records-detail-caret" data-expanded={open || undefined} size={14} aria-hidden="true" /></>;
}

function FactRow({ item, ownerLabels, onOpen }: { item: Item; ownerLabels: ReadonlyMap<string, string> | undefined; onOpen: () => void }) {
  const { lead, subject, after, meta, details } = activityLine(item);
  const codeRun = item.kind === "code_run" ? item : null;
  const [expanded, setExpanded] = useState(false);
  const detailId = useId();
  const hasRelated = item.detail.kind !== "raw_message" || item.kind === "creation" || item.kind === "work_change" && item.work_item_ids.length > 0;
  const inlineDetails = details ?? (!hasRelated || item.kind === "creation"
    ? [{ label: t("personal.activityDetail.record"), value: item.message_id }] : []);
  const inlineOnly = !hasRelated && inlineDetails.length > 0;
  const separateDetails = hasRelated && inlineDetails.length > 0;
  const toggle = () => setExpanded(value => !value);
  return <>
    <FeedRow data-kind={item.kind} className={separateDetails ? "records-row--with-details" : undefined}
      aria-haspopup={hasRecordedWorkNote(item) ? "dialog" : undefined}
      aria-expanded={inlineOnly ? expanded : undefined} aria-controls={inlineOnly ? detailId : undefined}
      onClick={event => { event.currentTarget.focus({ preventScroll: true }); if (inlineOnly) toggle(); else onOpen(); }}
      time={<Clock at={item.recorded_at} />} owner={ownerLabel(ownerLabels, item.context_id)} ending={<>{codeRunEnding(codeRun)}{separateDetails ? null : <DetailCaret open={expanded} />}</>} endingTone={codeRun !== null && codeRunFailed(codeRun) ? "error" : undefined}>
      {lead}{subject === undefined ? null : <> <strong>{subject}</strong></>}{after}{(codeRun !== null && !codeRunFailed(codeRun) && codeRun.terminal?.status !== "interrupted") || meta === undefined ? null : <span className="records-row-note">{meta}</span>}
    </FeedRow>
    {separateDetails ? <Button variant="icon" className="records-detail-button" aria-label={t("personal.activityDetail.technical")} aria-expanded={expanded} aria-controls={detailId} onClick={toggle}><CaretRight className="records-detail-caret" data-expanded={expanded || undefined} size={14} aria-hidden="true" /></Button> : null}
    {inlineDetails.length > 0 ? <div className="activity-technical" id={detailId} hidden={!expanded}><ActivityTechnicalDetails details={inlineDetails} /></div> : null}
  </>;
}

function ReplyGroup({ members, open, onToggle, ownerLabels, onOpen }: { members: readonly ReplyEntry[]; open: boolean; onToggle: () => void; ownerLabels: ReadonlyMap<string, string> | undefined; onOpen: (item: RunReturn) => void }) {
  return <>
    <FeedRow className="records-row--group" aria-expanded={open} onClick={onToggle} time={<Clock at={members[0]!.at} />}>
      <CaretRight className="records-row-caret" aria-hidden="true" size={12} weight="bold" />{t("personal.records.replyCount", { count: members.length })}
    </FeedRow>
    {open ? <ol className="records-group-members">{members.map(({ key, item }) => <li key={key}>
      <FeedRow className="records-row--member" time={<Clock at={item.recorded_at} />} owner={ownerLabel(ownerLabels, item.context_id)} onClick={() => onOpen(item)} ending={<DetailCaret />}>{item.inference_title}</FeedRow>
    </li>)}</ol> : null}
  </>;
}

function FiringGroup({ event, count, members, open, onToggle, ownerLabels, onOpen }: { event: EventFiredItem; count: number; members: readonly Entry[]; open: boolean; onToggle: () => void; ownerLabels: ReadonlyMap<string, string> | undefined; onOpen: (item: Item) => void }) {
  const { lead, subject, after } = activityLine(event);
  return <>
    <FeedRow className="records-row--group" aria-expanded={open} onClick={onToggle} time={<Clock at={members[0]!.at} />} owner={ownerLabel(ownerLabels, event.context_id)}>
      <CaretRight className="records-row-caret" aria-hidden="true" size={12} weight="bold" />{lead}{subject === undefined ? null : <> <strong>{subject}</strong></>} · {t("personal.records.firingCount", { count })}{event.command_summary == null ? null : after}
    </FeedRow>
    {open ? <ol className="records-group-members">{members.map(member => member.kind === "item" ? <li key={member.key}>
      <FactRow item={member.item} ownerLabels={ownerLabels} onOpen={() => onOpen(member.item)} />
    </li> : null)}</ol> : null}
  </>;
}

type RunProps = { observedAt: number; receivedAt: number; connectionId: string; onNavigate: Navigate; ownerLabels: ReadonlyMap<string, string> | undefined };

function RunEntry({ run, observedAt, receivedAt, connectionId, onNavigate, ownerLabels, part, member = false }: RunProps & { run: DashboardInferenceSummaryViewOutput; part?: string; member?: boolean }) {
  const owner = { connectionId, contextId: run.context_id, inferenceId: run.inference_id };
  const title = run.maintenance ? t("personal.activityLine.trigger.maintenance") : ANSWER_INTENTS.has(run.trigger_excerpt ?? "") ? t("personal.activityRunContinued") : interactionTitle(run.name);
  return <FeedRow className={member ? "records-run records-row--member" : "records-run"} onClick={() => onNavigate(owner, "records", { kind: "inference" })}
    time={<Clock at={run.admitted_at} />} owner={ownerLabel(ownerLabels, run.context_id)}
    endingClassName="records-run-state" endingTone={runTone(run.phase)} ending={<>
      <StatusDot tone={runTone(run.phase)} />{t(`personal.runPhase.${run.phase}`)}{isLiveRun(run) ? <> · <RunningDuration startedAt={run.started_at ?? run.admitted_at} observedAt={observedAt} receivedAt={receivedAt} /></> : run.started_at != null && run.settled_at != null ? <> · {formatSpan(Math.max(0, run.settled_at - run.started_at))}</> : null}<DetailCaret />
    </>}>
    <strong>{member ? part : title}</strong><span className="records-row-note">{!member && part !== undefined ? part : t("personal.activityExecutionRecord")}</span>{run.failure == null ? null : <span className="records-row-note">{failureCause(run)}</span>}
  </FeedRow>;
}

function RunGroup({ run, members, ...props }: RunProps & { run: DashboardInferenceSummaryViewOutput; members: readonly DashboardInferenceSummaryViewOutput[] }) {
  const [expanded, setExpanded] = useState(false);
  const count = members.length;
  return <>
    <FeedRow className="records-row--group" aria-expanded={expanded} onClick={() => setExpanded(value => !value)}
      time={<Clock at={run.admitted_at} />} owner={ownerLabel(props.ownerLabels, run.context_id)}
      endingTone={runTone(run.phase)} ending={<>{t("workbench.inferenceRequest.parts", { count })}<StatusDot tone={runTone(run.phase)} />{t(`personal.runPhase.${run.phase}`)}</>}>
      <CaretRight className="records-row-caret" aria-hidden="true" size={12} weight="bold" />
      <strong>{interactionTitle(run.name)}</strong>
    </FeedRow>
    {expanded ? <ol className="records-group-members">{members.map((member, index) => <li key={member.inference_id}>
      <RunEntry {...props} run={member} member part={t("workbench.inferenceRequest.part", { number: count - index, count })} />
    </li>)}</ol> : null}
  </>;
}

export function ActivityFeed({ items, runs = null, everyInference = false, observedAt = 0, receivedAt = 0, loadedFrom = null, connectionId, onNavigate, ownerLabels, recordKey }: {
  items: readonly Item[];
  runs?: readonly DashboardInferenceSummaryViewOutput[] | null;
  everyInference?: boolean;
  observedAt?: number;
  receivedAt?: number;
  loadedFrom?: number | null;
  connectionId: string;
  onNavigate: Navigate;
  ownerLabels?: ReadonlyMap<string, string>;
  recordKey?: string;
}) {
  // Keep the group open when more members join it.
  const [openReplies, setOpenReplies] = useState<ReadonlySet<string>>(() => new Set());
  const { open, dialog } = useRecordedWorkNote(item => openActivityDetail(item, connectionId, onNavigate));
  let previousDay = "";
  return <><FeedList showOwners={ownerLabels !== undefined}>{feedRows(feedEntries(items, runs, loadedFrom, recordKey, everyInference)).map((row) => {
    const day = dayOf(row.at);
    const header = day === previousDay ? null : <Text as="li" role="metadata" weight="semibold" className="records-day">{day}</Text>;
    previousDay = day;
    let body: ReactNode;
    if (row.kind === "firings") {
      const keys = row.members.map(member => member.key);
      const expanded = keys.some(key => openReplies.has(key));
      body = <FiringGroup event={row.event} count={row.count} members={row.members} open={expanded} ownerLabels={ownerLabels} onOpen={open} onToggle={() => setOpenReplies(current => {
        const next = new Set(current);
        for (const key of keys) if (expanded) next.delete(key); else next.add(key);
        return next;
      })} />;
    } else if (row.kind === "replies") {
      const keys = row.members.map(member => member.key);
      const expanded = keys.some(key => openReplies.has(key));
      body = <ReplyGroup members={row.members} open={expanded} ownerLabels={ownerLabels} onOpen={open} onToggle={() => setOpenReplies(current => {
        const next = new Set(current);
        for (const key of keys) if (expanded) next.delete(key); else next.add(key);
        return next;
      })} />;
    } else if (row.entry.kind === "inference") {
      const { run, part, grouped } = row.entry;
      const props = { run, observedAt, receivedAt, connectionId, onNavigate, ownerLabels };
      body = grouped && part !== undefined ? <RunGroup {...props} members={part.members} /> : <RunEntry {...props} part={part?.label} />;
    }
    else { const item = row.entry.item; body = <FactRow item={item} ownerLabels={ownerLabels} onOpen={() => open(item)} />; }
    return <Fragment key={row.key}>{header}<li className="records-entry" data-record-key={row.key} data-record-highlighted={row.key === recordKey || undefined}>{body}</li></Fragment>;
  })}</FeedList>{dialog}</>;
}

function HistoryFilters({ selection, onChange, types }: { types: readonly WorkHistorySelection["filter"][]; selection: WorkHistorySelection; onChange: (next: WorkHistorySelection) => void }) {
  const today = briefingDate(Date.now() / 1000);
  return <Cluster className="records-filters">
    <BriefingCalendar value={selection.dates ?? null} today={today} onChange={(dates) => onChange({ ...selection, range: "all", dates, recordKey: undefined })} onClear={() => onChange({ ...selection, range: "all", dates: null, recordKey: undefined })} />
    {types.length === 0 ? null : <Row gap="tight" className="records-types" role="group" aria-label={t("personal.records.typeLabel")}>{types.map(filter => <Button key={filter} variant="row" className="records-type" aria-pressed={selection.filter === filter} onClick={() => onChange({ ...selection, filter, recordKey: undefined })}>{t(`personal.records.type.${filter as (typeof TYPE_FILTERS)[number]}`)}</Button>)}</Row>}
  </Cluster>;
}

type ActivityQuery = { isPending: boolean; isPreparingPages: boolean; isError: boolean; error: Error | null; isFetchNextPageError: boolean; isFetchingNextPage: boolean; hasNextPage: boolean; fetchNextPage: () => Promise<unknown>; refetch: () => Promise<unknown>; data: { pages: readonly { items: readonly Item[]; since: number | null }[] } | undefined };

/** Requests the next recorded cursor page when the feed boundary comes into view. */
function OlderPages({ query, aggregate = false, creationUnavailable = false }: { query: ActivityQuery; aggregate?: boolean; creationUnavailable?: boolean }) {
  const sentinel = useRef<HTMLDivElement>(null);
  const { hasNextPage, isFetchingNextPage, isFetchNextPageError, fetchNextPage } = query;
  useEffect(() => {
    const node = sentinel.current;
    if (node === null || !hasNextPage || isFetchingNextPage || isFetchNextPageError || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((seen) => {
      if (!seen.some((entry) => entry.isIntersecting)) return;
      observer.disconnect();
      void fetchNextPage();
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, [hasNextPage, isFetchingNextPage, isFetchNextPageError, fetchNextPage]);
  return <Grid columns="implicit" ref={sentinel} className="perdura-text-metadata records-more" data-exhausted={!hasNextPage && !creationUnavailable}>
    {isFetchNextPageError ? <FailureNote aggregate={aggregate} failure={query.error} /> : isFetchingNextPage ? <LoadingIndicator label={t("personal.records.loadingOlder")} /> : hasNextPage ? null : creationUnavailable ? <><span role="status">{t("personal.records.olderUnavailable")}</span><Button variant="secondary" size="sm" onClick={() => { void query.refetch(); }}>{t("personal.retry")}</Button></> : <span>{t("personal.records.exhausted")}</span>}
  </Grid>;
}

function dailyActivityItems(items: readonly Item[]): Item[] {
  const latest = new Map<string, Item>();
  for (const item of items) {
    const category = item.kind === "interaction_request" || item.kind === "interaction_response" ? "decision"
      : item.kind === "work_change" || item.kind === "inference_returned" ? "progress"
      : item.kind === "result_submission" ? "result"
      : (item.kind === "code_run" || item.kind === "code_run_outcome") && (item.terminal?.status === "failed" || item.terminal?.status === "cancelled") ? "exception" : null;
    if (category === null) continue;
    const previous = latest.get(category);
    if (previous === undefined || item.recorded_at > previous.recorded_at || item.recorded_at === previous.recorded_at && item.source_seq > previous.source_seq) latest.set(category, item);
  }
  return [...latest.values()].sort((left, right) => left.recorded_at - right.recorded_at);
}

/** How an activity page with nothing to show says so: what will appear, or, when filters narrowed it, a way back. */
type ActivityEmpty = { body: string; onClearFilters: (() => void) | null };

function ActivityEmptyState({ empty }: { empty: ActivityEmpty }) {
  const icon = <ClockCounterClockwise aria-hidden="true" size={24} />;
  return empty.onClearFilters === null
    ? <SurfaceEmptyState icon={icon} title={t("personal.records.emptyTitle")} body={empty.body} />
    : <SurfaceEmptyState icon={icon} title={t("personal.records.filteredTitle")} body={t("personal.records.filteredBody")} action={<Button variant="secondary" size="sm" onClick={empty.onClearFilters}>{t("personal.records.clearFilters")}</Button>} />;
}

function ActivityContent({ query, connectionId, readingKey, observedAt, receivedAt, onNavigate, runs, everyInference = false, ownerLabels, empty, groupByOwner = false, creationUnavailable = false, recordKey, recordFallback }: { recordKey?: string; recordFallback?: Item; empty: ActivityEmpty; groupByOwner?: boolean; query: ActivityQuery; connectionId: string; readingKey: string; observedAt?: number; receivedAt?: number; onNavigate: Navigate; runs?: readonly DashboardInferenceSummaryViewOutput[] | null; everyInference?: boolean; ownerLabels?: ReadonlyMap<string, string>; creationUnavailable?: boolean }) {
  const items = useMemo(() => {
    const byId = new Map<string, Item>();
    for (const page of query.data?.pages ?? []) for (const item of page.items) {
      const id = activityIdentity(item);
      if (!byId.has(id)) byId.set(id, item);
    }
    // A receipt can name an exact record whose ownership it established through its opening episode or wait.
    if (recordFallback !== undefined && query.data !== undefined && !query.isPreparingPages && !query.hasNextPage && !query.isError) {
      const id = activityIdentity(recordFallback);
      if (!byId.has(id)) byId.set(id, recordFallback);
    }
    return [...byId.values()];
  }, [query.data, query.isPreparingPages, query.hasNextPage, query.isError, recordFallback]);
  const records = useMemo(() => {
    const head = new Set(query.data?.pages[0]?.items.map(activityIdentity) ?? []);
    return items.map((item) => { const id = activityIdentity(item); return { id, live: head.has(id) }; });
  }, [items, query.data?.pages]);
  const dailyGroups = groupByOwner ? [...new Set(items.map(item => item.context_id))].map(contextId => ({ contextId, items: dailyActivityItems(items.filter(item => item.context_id === contextId)) })).filter(group => group.items.length > 0).sort((left, right) => Math.max(...right.items.map(item => item.recorded_at)) - Math.max(...left.items.map(item => item.recorded_at))) : [];
  const reading = useHistoryReadingPosition(readingKey, records, runs);
  const arrived = useRef<string | null>(null);
  const hasRecord = recordKey !== undefined && items.some(item => activityIdentity(item) === recordKey);
  useLayoutEffect(() => {
    const anchor = reading.ref.current?.querySelector<HTMLElement>("[data-record-highlighted]");
    if (anchor == null || recordKey === undefined) { arrived.current = null; return; }
    const visit = JSON.stringify([readingKey, recordKey]);
    if (arrived.current === visit) return;
    arrived.current = visit;
    const row = anchor.querySelector("button");
    row?.focus({ preventScroll: true });
    anchor.scrollIntoView({ block: "center", inline: "nearest" });
  }, [reading.ref, readingKey, recordKey, hasRecord]);
  useEffect(() => {
    if (recordKey !== undefined && !hasRecord && query.hasNextPage && !query.isFetchingNextPage && !query.isError) void query.fetchNextPage();
  }, [recordKey, hasRecord, query.hasNextPage, query.isFetchingNextPage, query.isError, query.fetchNextPage]);
  if (query.isPending) return <LoadingIndicator layout="block" label={t("app.router.pendingLabel")} />;
  if (query.isError && query.data === undefined && !query.isFetchNextPageError) return <RetryableFailure connectionId={connectionId} aggregate={ownerLabels !== undefined} failure={query.error} onRetry={() => { void query.refetch(); }} />;
  const since = query.data?.pages[0]?.since ?? null;
  const loaded = query.hasNextPage && items.length > 0 ? Math.min(...items.map((item) => item.recorded_at)) : null;
  const loadedFrom = loaded === null ? since : since === null ? loaded : Math.max(loaded, since);
  const hasVisibleRecords = groupByOwner ? dailyGroups.length > 0 : feedEntries(items, runs ?? null, loadedFrom, undefined, everyInference).length > 0;
  return <div ref={reading.ref} className="records-reading">
    {query.isError && !query.isFetchNextPageError ? <RetryableFailure connectionId={connectionId} aggregate={ownerLabels !== undefined} failure={query.error} retained onRetry={() => { void query.refetch(); }} /> : null}
    {!hasVisibleRecords && !query.hasNextPage && !creationUnavailable ? <ActivityEmptyState empty={empty} /> : groupByOwner ? <Grid columns="single" gap="page">{dailyGroups.map(({ contextId, items: summaryItems }) => <section className="personal-daily-change-group" key={contextId}><header><Button variant="row" onClick={() => onNavigate({ connectionId, contextId, inferenceId: null }, "progress")}><strong>{ownerLabels?.get(contextId) ?? t("personal.unknownWorkSource")}</strong></Button><Button variant="link" size="sm" onClick={() => onNavigate({ connectionId, contextId, inferenceId: null }, "records")}>{t("personal.completeRecords")}</Button></header><ActivityFeed items={summaryItems} connectionId={connectionId} onNavigate={onNavigate} /></section>)}</Grid> : <ActivityFeed items={items} runs={runs} everyInference={everyInference} observedAt={observedAt} receivedAt={receivedAt} loadedFrom={loadedFrom} connectionId={connectionId} onNavigate={onNavigate} ownerLabels={ownerLabels} recordKey={recordKey} />}
    {hasVisibleRecords || query.hasNextPage || query.isFetchingNextPage || query.isFetchNextPageError || creationUnavailable ? <OlderPages aggregate={ownerLabels !== undefined} query={query} creationUnavailable={creationUnavailable} /> : null}
    {!groupByOwner && reading.away ? <Row justify="center" className="records-latest"><Button variant="secondary" className="records-latest-button" aria-label={t("personal.historyLatest", { count: reading.unseen })} onClick={reading.jump}><ArrowUp aria-hidden="true" size={18} />{reading.unseen === 0 ? null : <span className="records-latest-count">{reading.unseen}</span>}</Button></Row> : null}
  </div>;
}

/** A Work's Records: one feed narrowed by time range and by type, loading older pages as the reader scrolls. */
export function WorkActivityRecords({ target, onNavigate, selection, onSelection, recordFallback }: { recordFallback?: Item; target: ContextTarget; onNavigate: Navigate; selection: WorkHistorySelection; onSelection: (selection: WorkHistorySelection) => void }) {
  const { api } = useConnectionApi(target.connectionId);
  const live = { ...target, inferenceId: null };
  const query = useContextActivity(api, live, selection);
  const showRuns = selection.workItemId === null && selection.eventId === null && (selection.filter === "all" || selection.filter === "code_runs" || selection.filter === "inferences");
  const runs = useContextRunsQuery(api, showRuns ? live : null);
  const unreadable = runs.data?.unreadable?.length ?? 0;
  const creationUnavailable = query.data?.pages[0]?.creation_evidence === "unavailable";
  const filtered = selection.filter !== defaultHistory.filter || selection.range !== defaultHistory.range || selection.dates != null;
  const clear = () => { const next = { ...selection, filter: defaultHistory.filter, range: defaultHistory.range, dates: null, recordKey: undefined }; query.resetSelection(next); onSelection(next); };
  if (api === null) return <SourceUnavailable />;
  return <div className="records">
    <HistoryFilters types={TYPE_FILTERS} selection={selection} onChange={(next) => { query.resetSelection(next); onSelection(next); }} />
    {showRuns && unreadable > 0 ? <Text role="metadata">{t("personal.records.unreadableRuns", { count: unreadable })}</Text> : null}
    <ActivityContent query={query} readingKey={historyReadingKey(target.connectionId, target.contextId, selection)} observedAt={runs.data?.observed_at} receivedAt={runs.dataUpdatedAt} connectionId={target.connectionId} onNavigate={onNavigate} runs={showRuns ? runs.data?.items : null} everyInference={selection.filter === "inferences"} recordKey={selection.recordKey} recordFallback={recordFallback} creationUnavailable={creationUnavailable} empty={{ body: t("personal.records.emptyBody"), onClearFilters: filtered ? clear : null }} />
  </div>;
}

function useContextTitleLabels(api: ApiClient | null, connectionId: string | null): ReadonlyMap<string, string> {
  const directory = useContextDirectoryQuery(api, connectionId);
  const personal = usePersonalContextQuery(api, connectionId);
  return new Map([
    ...personal.data === undefined ? [] : [[personal.data.context_id, personal.data.title ?? t("personal.personalAgent")] as const],
    ...directory.data?.items.flatMap((item) => item.title == null ? [] : [[item.context_id, item.title] as const]) ?? [],
  ]);
}

export function GlobalActivityRecords({ selection, onSelection, onNavigate, groupByOwner = false, connection, workspaceId }: { groupByOwner?: boolean; connection?: string; workspaceId?: string; selection: WorkHistorySelection; onSelection: (selection: WorkHistorySelection) => void; onNavigate: Navigate }) {
  const { api, connectionId } = useConnectionApi(connection ?? null);
  const query = useGlobalActivity(api, connectionId, selection, workspaceId);
  const labels = useContextTitleLabels(api, connectionId);
  const unavailable = (query.data?.pages ?? []).flatMap(page => page.unavailable ?? []).map(item => ({ context_id: item.context_id, title: item.title, unavailable_reason: null, unavailable_context_id: item.unavailable_context_id, unavailable_cause: item.cause, unavailable_failure: item.failure, unavailable_plugins: item.plugins }));
  const filtered = selection.range !== "all" || selection.dates != null || !groupByOwner && selection.filter !== "all";
  const clear = () => { const next = { ...selection, range: "all" as const, dates: null, recordKey: undefined, filter: groupByOwner ? selection.filter : "all" as const }; query.resetSelection(next); onSelection(next); };
  return <div className="records"><HistoryFilters types={groupByOwner ? [] : GLOBAL_TYPE_FILTERS} selection={selection} onChange={(next) => { query.resetSelection(next); onSelection(next); }} />{api === null || connectionId === null ? <SourceUnavailable /> : <><AvailabilityNotice connectionId={connectionId} sources={unavailable} /><ActivityContent query={query} groupByOwner={groupByOwner} readingKey={historyReadingKey(connectionId, workspaceId ?? null, selection)} recordKey={selection.recordKey} connectionId={connectionId} onNavigate={onNavigate} ownerLabels={labels} empty={{ body: t("personal.records.emptyGlobalBody"), onClearFilters: filtered ? clear : null }} /></>}</div>;
}
