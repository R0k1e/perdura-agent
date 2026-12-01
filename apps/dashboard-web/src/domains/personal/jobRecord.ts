import type { DashboardContextDirectoryItemViewOutput, DashboardRunSummaryViewOutput } from "@/generated/ui/schemas";
import type { ActivityItem, ActivityLineParts } from "./activityLine";
import { activityIdentity } from "./activityLine";
import { formatSpan } from "@/primitives/span";
import { formatTimes } from "./figures";
import { t } from "@/infra/i18n/t";

type StepOutcome = Extract<ActivityItem, { kind: "step_outcome" }>;
type WorkChange = Extract<ActivityItem, { kind: "work_change" }>;

/** A record longer than this keeps its first and last rows around one row that counts the rest. */
export const RECORD_ROWS = 14;
const RECORD_HEAD = 4;

/** One row of a job's record. */
export type RecordRow =
  | Readonly<{ kind: "fact"; key: string; at: number; item: ActivityItem; stop: boolean }>
  | Readonly<{ kind: "fired"; key: string; at: number; item: Extract<ActivityItem, { kind: "event_fired" }>; last: Extract<ActivityItem, { kind: "event_fired" }>; count: number; /** The wait this firing resolved, with nothing between them. */ resumed?: Extract<ActivityItem, { kind: "work_change" }> }>
  | Readonly<{ kind: "waited"; key: string; at: number; /** The first registration. */ item: WorkChange; /** The first resumption. */ resumed: WorkChange; /** The last resumption. */ last: WorkChange; count: number; /** Seconds waited across every pair. */ waited: number }>
  | Readonly<{ kind: "steps"; key: string; at: number; item: ActivityItem; count: number }>
  | Readonly<{ kind: "hidden"; key: string; count: number; steps: number; item?: ActivityItem }>;

const identity = (item: ActivityItem) => JSON.stringify([item.context_id, item.message_id]);

const ended = (item: ActivityItem): item is StepOutcome => item.kind === "step_outcome" && ["failed", "error", "cancelled"].includes(item.terminal.kind) && !item.terminal.interrupted;

/** The Run a job's execution finally stopped on: the newest one when it failed for good or was cancelled. */
export function stoppedRunId(runs: readonly Pick<DashboardRunSummaryViewOutput, "run_id" | "phase" | "admitted_at">[], attentionRunId: string | null | undefined): string | null {
  const newest = [...runs].sort((left, right) => right.admitted_at - left.admitted_at)[0];
  if (attentionRunId != null) return attentionRunId;
  return newest?.phase === "cancelled" ? newest.run_id : null;
}

/**
 * The failed or stopped Steps that are where the execution ended: the last Step
 * of the Run the job finally stopped on. A Step the execution went on from is
 * ordinary work, whatever it recorded.
 */
export function finalStops(items: readonly ActivityItem[], stoppedRunOf: (contextId: string) => string | null): ReadonlySet<ActivityItem> {
  const newest = new Map<string, number>();
  for (const item of items) {
    if (item.kind !== "step_outcome" && item.kind !== "goal_returned" && item.kind !== "step") continue;
    const key = JSON.stringify([item.context_id, item.run_id]);
    newest.set(key, Math.max(newest.get(key) ?? 0, item.source_seq));
  }
  return new Set(items.filter(item => ended(item) && stoppedRunOf(item.context_id) === item.run_id && newest.get(JSON.stringify([item.context_id, item.run_id])) === item.source_seq));
}

/** The Run a listed workspace finally stopped on, by the backend rule that shows it as needing attention. */
export function stoppedRunOfDirectory(directory: readonly Pick<DashboardContextDirectoryItemViewOutput, "context_id" | "latest_run" | "failed_run_count">[], contextId: string): string | null {
  const run = directory.find(item => item.context_id === contextId);
  const latest = run?.latest_run;
  if (latest == null) return null;
  return latest.phase === "cancelled" || (latest.phase === "failed" && (run?.failed_run_count ?? 0) > 0) ? latest.run_id : null;
}

const WAIT_NAMES = new Set(["work.wait.registered", "work.wait.resolved", "work.wait.withdrawn", "work.wait.deadline_noticed", "work.wait.condition_failed"]);

/** A wait on the person's answer repeats the request and the answer the record already holds. */
function recordsWait(item: Extract<ActivityItem, { kind: "work_change" }>): boolean {
  return WAIT_NAMES.has(item.message_name) && !(item.wait?.subjects ?? []).every(subject => subject.kind === "answer");
}

/** A wait for a time alone: what the job does when it waits out an interval itself. */
function waitsForTime(item: WorkChange): boolean {
  const subjects = item.wait?.subjects ?? [];
  return subjects.length > 0 && subjects.every(subject => subject.kind === "time");
}

/** Whether a resumption ends the registration in front of it: the same wait, registered at the same moment. */
function resumes(registered: WorkChange, resolved: WorkChange): boolean {
  return registered.message_name === "work.wait.registered" && waitsForTime(registered)
    && registered.wait?.registered_at === resolved.wait?.registered_at
    && JSON.stringify(registered.wait?.subjects) === JSON.stringify(resolved.wait?.subjects);
}

const waitedFor = (resolved: WorkChange) => Math.max(0, resolved.recorded_at - (resolved.wait?.registered_at ?? resolved.recorded_at));

/**
 * One record of a workspace's job, oldest first: requests to the person and
 * their answers, the waits the Agent registered and what resolved them, event
 * firings, result submissions and the Step the execution finally stopped on.
 * Ordinary Steps between two rows are one count row; repeated firings of one
 * subscription with nothing between them are one row. A wait for a time and
 * its resumption are one row, and consecutive ones fold into it with the Steps
 * between them, as a timer's firings do.
 */
export function jobRecord(items: readonly ActivityItem[], stoppedRunOf: (contextId: string) => string | null, stepCounts: Readonly<Record<string, number>> = {}): RecordRow[] {
  const stops = finalStops(items, stoppedRunOf);
  const stoppedSteps = new Set([...stops].map(stop => stop.kind === "step_outcome" ? stop.step_id : ""));
  const ordered = [...new Map(items.map(item => [identity(item), item])).values()].sort((left, right) => left.recorded_at - right.recorded_at || left.source_seq - right.source_seq || (left.source_subposition ?? 0) - (right.source_subposition ?? 0));
  const rows: RecordRow[] = [];
  let pending: { first: ActivityItem; count: number; wake: string | null } | null = null;
  const settleSteps = () => {
    // Steps are counted between two rows; those before the first row or after the last are not.
    if (pending !== null && rows.length > 0) rows.push({ kind: "steps", key: `steps:${identity(pending.first)}`, at: pending.first.recorded_at, item: pending.first, count: pending.count });
    pending = null;
  };
  for (const item of ordered) {
    // Every Step has its own fact; the outcome facts only add what a Step ended with.
    if (item.kind === "goal_returned" || (item.kind === "step_outcome" && !stops.has(item))) continue;
    if (item.kind === "step") {
      if (stoppedSteps.has(item.step_id)) continue;
      const wake = item.run_wake_message_id ?? null;
      const count = stepCounts[item.message_id] ?? 1;
      pending = pending === null ? { first: item, count, wake } : {
        first: pending.first, count: pending.count + count, wake: pending.wake === wake ? wake : null,
      };
      continue;
    }
    if (item.kind === "event_fired") {
      if (item.spawn != null) {
        settleSteps();
        rows.push({ kind: "fact", key: activityIdentity(item), at: item.recorded_at, item, stop: false });
        continue;
      }
      const previous = rows.at(-1);
      if (previous?.kind === "fired" && previous.item.context_id === item.context_id && previous.item.event_id === item.event_id
        && (pending === null || pending.wake === previous.last.message_id)) {
        // The Steps that answered the previous wake are part of this group.
        pending = null;
        rows[rows.length - 1] = { ...previous, last: item, count: previous.count + 1 };
        continue;
      }
      settleSteps();
      rows.push({ kind: "fired", key: identity(item), at: item.recorded_at, item, last: item, count: 1 });
      continue;
    }
    if (item.kind === "work_change" && item.message_name === "work.wait.resolved") {
      const previous = rows.at(-1);
      const awaited = previous?.kind === "fired" && (
        (item.resolution_message_ids?.length ?? 0) > 0
          ? item.resolution_message_ids?.includes(previous.last.message_id)
          : (item.wait?.subjects ?? []).some(subject => subject.kind === "event" && subject.event_id === previous.item.event_id)
      );
      if (pending === null && previous?.kind === "fired" && previous.resumed === undefined && awaited) {
        rows[rows.length - 1] = { ...previous, resumed: item };
        continue;
      }
      // A later firing of a folded group resolves the same wait again.
      if (previous?.kind === "fired" && previous.count > 1 && awaited) continue;
    }
    if (item.kind === "work_change" && item.message_name === "work.wait.resolved" && pending === null) {
      const previous = rows.at(-1);
      if (previous?.kind === "fact" && previous.item.kind === "work_change" && resumes(previous.item, item)) {
        // The Steps between the last resumption and this registration answered that wake.
        const before = rows.at(-2)?.kind === "steps" ? rows.at(-3) : rows.at(-2);
        const group = before?.kind === "waited" ? before : undefined;
        if (group !== undefined) {
          rows.splice(rows.lastIndexOf(group), rows.length, { ...group, last: item, count: group.count + 1, waited: group.waited + waitedFor(item) });
        } else {
          rows[rows.length - 1] = { kind: "waited", key: previous.key, at: previous.at, item: previous.item, resumed: item, last: item, count: 1, waited: waitedFor(item) };
        }
        continue;
      }
    }
    if (item.kind === "work_change" && item.message_name === "work.wait.registered") {
      const previous = rows.at(-1);
      const subjects = item.wait?.subjects ?? [];
      // Waiting again on the subscription that just fired continues its group.
      if (previous?.kind === "fired" && subjects.length > 0
        && subjects.every(subject => subject.kind === "event" && subject.event_id === previous.item.event_id)) continue;
    }
    const cancelled = item.kind === "work_change" && item.message_name === "work.cancelled";
    const record = cancelled || item.kind === "interaction_request" || item.kind === "interaction_response" || item.kind === "result_submission" || stops.has(item)
      || (item.kind === "work_change" && recordsWait(item));
    if (!record) continue;
    settleSteps();
    rows.push({ kind: "fact", key: identity(item), at: item.recorded_at, item, stop: cancelled || stops.has(item) });
  }
  // Steps after the last row are not between two rows.
  return rows;
}

/** A long record keeps its first and last rows around one row that states how many are hidden. */
export function shortRecord(rows: readonly RecordRow[]): RecordRow[] {
  const tail = RECORD_ROWS - RECORD_HEAD - 1;
  const firstHidden = rows[RECORD_HEAD];
  const shortened: readonly RecordRow[] = rows.length <= RECORD_ROWS ? rows : [
    ...rows.slice(0, RECORD_HEAD),
    { kind: "hidden", key: "hidden", count: rows.length - RECORD_HEAD - tail, steps: 0, item: firstHidden?.item },
    ...rows.slice(-tail),
  ];
  const merged: RecordRow[] = [];
  for (const row of shortened) {
    const previous = merged.at(-1);
    if (previous?.kind === "steps" && row.kind === "steps") {
      merged[merged.length - 1] = { ...previous, count: previous.count + row.count };
    } else if (previous?.kind === "steps" && row.kind === "hidden") {
      merged[merged.length - 1] = { ...row, steps: row.steps + previous.count, item: previous.item };
    } else if (previous?.kind === "hidden" && row.kind === "steps") {
      merged[merged.length - 1] = { ...previous, steps: previous.steps + row.count };
    } else {
      merged.push(row);
    }
  }
  return merged;
}

const CHOICES: ReadonlySet<string> = new Set(["choose_one", "choose_many", "approval"]);

/** What a row states, in the words Activity uses for the same facts. */
export function recordRowParts(row: RecordRow, base: (item: ActivityItem) => ActivityLineParts, stopCause: string | null): ActivityLineParts {
  switch (row.kind) {
    case "fact": {
      const parts = base(row.item);
      // An answer states the choice; the question is the row above it.
      if (row.item.kind === "interaction_response") return { lead: parts.lead, ...(parts.subject === undefined || CHOICES.has(row.item.summary.intent) === false ? {} : { subject: parts.subject }) };
      return row.stop && stopCause !== null ? { ...parts, meta: stopCause } : parts;
    }
    case "fired": {
      const parts = base(row.item);
      const after = row.count > 1 ? `${parts.after ?? ""} · ${formatTimes(row.count)}` : parts.after;
      // The firing and the wait it resolved read as one row: what arrived, then how long the job had waited.
      const waited = row.resumed === undefined ? undefined : base(row.resumed).meta;
      const span = row.count > 1 ? formatSpan(row.last.recorded_at - row.at) : undefined;
      const meta = [span, waited].filter(value => value !== undefined).join(" · ");
      return { ...parts, ...(after === undefined ? {} : { after }), ...(meta === "" ? {} : { meta }) };
    }
    case "waited": {
      // One wait reads as its resumption; repeated waits state how often, how far apart and how long in all.
      if (row.count === 1) return base(row.last);
      const every = formatSpan((row.last.recorded_at - row.resumed.recorded_at) / (row.count - 1));
      return {
        lead: t("personal.record.timeWaits"),
        after: ` · ${formatTimes(row.count)}`,
        meta: `${t("personal.record.every", { interval: every })} · ${t("personal.record.waitedInAll", { duration: formatSpan(row.waited) })}`,
      };
    }
    case "steps": return { lead: t("personal.record.steps", { count: row.count }) };
    case "hidden": {
      const hidden = t("personal.record.hidden", { count: row.count });
      return { lead: row.steps === 0 ? hidden : `${t("personal.record.steps", { count: row.steps })} · ${hidden}` };
    }
  }
}
