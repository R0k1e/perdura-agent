import type { DashboardContextDirectoryItemViewOutput, DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";
import type { ActivityItem, ActivityLineParts } from "./activityLine";
import { formatSpan } from "@/primitives/span";
import { formatTimes } from "./figures";
import { t } from "@/infra/i18n/t";

type CodeRunOutcome = Extract<ActivityItem, { kind: "code_run_outcome" }>;

/** A record longer than this keeps its first and last rows around one row that counts the rest. */
export const RECORD_ROWS = 14;
const RECORD_HEAD = 4;

/** One row of a job's record. */
export type RecordRow =
  | Readonly<{ kind: "fact"; key: string; at: number; item: ActivityItem; stop: boolean }>
  | Readonly<{ kind: "fired"; key: string; at: number; item: Extract<ActivityItem, { kind: "event_fired" }>; last: Extract<ActivityItem, { kind: "event_fired" }>; count: number }>
  | Readonly<{ kind: "code_runs"; key: string; at: number; item: ActivityItem; count: number }>
  | Readonly<{ kind: "hidden"; key: string; count: number; codeRuns: number; item?: ActivityItem }>;

const identity = (item: ActivityItem) => JSON.stringify([item.context_id, item.message_id]);

const ended = (item: ActivityItem): item is CodeRunOutcome => item.kind === "code_run_outcome" && (item.terminal.status === "failed" || item.terminal.status === "cancelled");

/** The Run a job's execution finally stopped on: the newest one when it failed for good or was cancelled. */
export function stoppedRunId(runs: readonly Pick<DashboardInferenceSummaryViewOutput, "inference_id" | "phase" | "admitted_at">[], attentionRunId: string | null | undefined): string | null {
  const newest = [...runs].sort((left, right) => right.admitted_at - left.admitted_at)[0];
  if (attentionRunId != null) return attentionRunId;
  return newest?.phase === "cancelled" ? newest.inference_id : null;
}

/**
 * The failed or stopped CodeRuns that are where the execution ended: the last CodeRun
 * of the Run the job finally stopped on. A CodeRun the execution went on from is
 * ordinary work, whatever it recorded.
 */
export function finalStops(items: readonly ActivityItem[], stoppedRunOf: (contextId: string) => string | null): ReadonlySet<ActivityItem> {
  const newest = new Map<string, number>();
  for (const item of items) {
    if (item.kind !== "code_run_outcome" && item.kind !== "inference_returned" && item.kind !== "code_run") continue;
    const key = JSON.stringify([item.context_id, item.inference_id]);
    newest.set(key, Math.max(newest.get(key) ?? 0, item.source_seq));
  }
  return new Set(items.filter(item => ended(item) && item.inference_id !== null && stoppedRunOf(item.context_id) === item.inference_id && newest.get(JSON.stringify([item.context_id, item.inference_id])) === item.source_seq));
}

/** The Run a listed workspace finally stopped on, by the backend rule that shows it as needing attention. */
export function stoppedRunOfDirectory(directory: readonly Pick<DashboardContextDirectoryItemViewOutput, "context_id" | "latest_inference" | "failed_inference_count">[], contextId: string): string | null {
  const run = directory.find(item => item.context_id === contextId);
  const latest = run?.latest_inference;
  if (latest == null) return null;
  return latest.phase === "cancelled" || (latest.phase === "failed" && (run?.failed_inference_count ?? 0) > 0) ? latest.inference_id : null;
}

/**
 * One record of a workspace's job, oldest first: requests to the person and
 * their answers, event firings, result submissions and the CodeRun the execution
 * finally stopped on. Ordinary CodeRuns between two rows are one count row;
 * repeated firings of one subscription with nothing between them are one row.
 */
export function jobRecord(items: readonly ActivityItem[], stoppedRunOf: (contextId: string) => string | null, codeRunCounts: Readonly<Record<string, number>> = {}): RecordRow[] {
  const stops = finalStops(items, stoppedRunOf);
  const stoppedCodeRuns = new Set([...stops].map(stop => stop.kind === "code_run_outcome" ? stop.code_run_id : ""));
  const ordered = [...new Map(items.map(item => [identity(item), item])).values()].sort((left, right) => left.recorded_at - right.recorded_at || left.source_seq - right.source_seq || (left.source_subposition ?? 0) - (right.source_subposition ?? 0));
  const rows: RecordRow[] = [];
  let pending: { first: ActivityItem; count: number; wake: string | null } | null = null;
  const settleCodeRuns = () => {
    // CodeRuns are counted between two rows; those before the first row or after the last are not.
    if (pending !== null && rows.length > 0) rows.push({ kind: "code_runs", key: `codeRuns:${identity(pending.first)}`, at: pending.first.recorded_at, item: pending.first, count: pending.count });
    pending = null;
  };
  for (const item of ordered) {
    // Every CodeRun has its own fact; the outcome facts only add what a CodeRun ended with.
    if (item.kind === "inference_returned" || (item.kind === "code_run_outcome" && !stops.has(item))) continue;
    if (item.kind === "code_run") {
      if (stoppedCodeRuns.has(item.code_run_id)) continue;
      const wake = item.inference_wake_message_id ?? null;
      const count = codeRunCounts[item.message_id] ?? 1;
      pending = pending === null ? { first: item, count, wake } : {
        first: pending.first, count: pending.count + count, wake: pending.wake === wake ? wake : null,
      };
      continue;
    }
    if (item.kind === "event_fired") {
      const previous = rows.at(-1);
      if (previous?.kind === "fired" && previous.item.context_id === item.context_id && previous.item.event_id === item.event_id
        && (pending === null || pending.wake === previous.last.message_id)) {
        // The CodeRuns that answered the previous wake are part of this group.
        pending = null;
        rows[rows.length - 1] = { ...previous, last: item, count: previous.count + 1 };
        continue;
      }
      settleCodeRuns();
      rows.push({ kind: "fired", key: identity(item), at: item.recorded_at, item, last: item, count: 1 });
      continue;
    }
    const cancelled = item.kind === "work_change" && item.message_name === "work.cancelled";
    const record = cancelled || item.kind === "interaction_request" || item.kind === "interaction_response" || item.kind === "result_submission" || stops.has(item);
    if (!record) continue;
    settleCodeRuns();
    rows.push({ kind: "fact", key: identity(item), at: item.recorded_at, item, stop: cancelled || stops.has(item) });
  }
  // CodeRuns after the last row are not between two rows.
  return rows;
}

/** A long record keeps its first and last rows around one row that states how many are hidden. */
export function shortRecord(rows: readonly RecordRow[]): RecordRow[] {
  const tail = RECORD_ROWS - RECORD_HEAD - 1;
  const firstHidden = rows[RECORD_HEAD];
  const shortened: readonly RecordRow[] = rows.length <= RECORD_ROWS ? rows : [
    ...rows.slice(0, RECORD_HEAD),
    { kind: "hidden", key: "hidden", count: rows.length - RECORD_HEAD - tail, codeRuns: 0, item: firstHidden?.item },
    ...rows.slice(-tail),
  ];
  const merged: RecordRow[] = [];
  for (const row of shortened) {
    const previous = merged.at(-1);
    if (previous?.kind === "code_runs" && row.kind === "code_runs") {
      merged[merged.length - 1] = { ...previous, count: previous.count + row.count };
    } else if (previous?.kind === "code_runs" && row.kind === "hidden") {
      merged[merged.length - 1] = { ...row, codeRuns: row.codeRuns + previous.count, item: previous.item };
    } else if (previous?.kind === "hidden" && row.kind === "code_runs") {
      merged[merged.length - 1] = { ...previous, codeRuns: previous.codeRuns + row.count };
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
      const meta = row.count > 1 ? formatSpan(row.last.recorded_at - row.at) : undefined;
      return { ...parts, ...(after === undefined ? {} : { after }), ...(meta === undefined ? {} : { meta }) };
    }
    case "code_runs": return { lead: t("personal.record.codeRuns", { count: row.count }) };
    case "hidden": {
      const hidden = t("personal.record.hidden", { count: row.count });
      return { lead: row.codeRuns === 0 ? hidden : `${t("personal.record.codeRuns", { count: row.codeRuns })} · ${hidden}` };
    }
  }
}
