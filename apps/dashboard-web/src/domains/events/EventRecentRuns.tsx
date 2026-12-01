import { Inline, Text } from "@/primitives/StyleUtilities";
import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { ContextQueryView } from "@/domains/personal/ContextQueryView";
import { t } from "@/infra/i18n/t";
import { formatTimestamp, OutcomeClass, outcomeClassOf, outcomeLabel } from "./eventsFormat";
import type { EventActivity } from "./eventsFormat";
import { useContextEventActivity } from "./eventsQueries";

const RECENT_RUN_LIMIT = 5;

type RecentRun = Readonly<{ id: string; at: number; outcome: OutcomeClass; label: string; line: string | null }>;

function firstLine(text: string | null | undefined): string | null {
  return text?.split("\n").map((line) => line.trim()).find((line) => line !== "") ?? null;
}

/**
 * One fire that started a program, as a run: when, how it ended, and the first
 * line of what went wrong. A command that ran to an end with a non-zero exit
 * status failed, whatever its Operation records; the line is then the first
 * line it wrote to standard error.
 */
function recentRun(item: EventActivity): RecentRun | null {
  if ("rejection" in item || item.execution.kind === "msg") return null;
  const execution = item.execution;
  const base = { id: item.activity_id, at: item.occurred_at };
  if (execution.kind === "spawn") {
    if (!execution.selected) return null;
    if (item.outcome === "succeeded" && execution.exit_code != null && execution.exit_code !== 0) {
      return { ...base, outcome: OutcomeClass.FAILED, label: t("events.recentRuns.exited", { code: execution.exit_code }), line: execution.stderr_line ?? null };
    }
    return { ...base, outcome: outcomeClassOf(item), label: outcomeLabel(item), line: firstLine(execution.error) };
  }
  return { ...base, outcome: outcomeClassOf(item), label: outcomeLabel(item), line: firstLine(execution.error) };
}

export function recentRuns(records: readonly EventActivity[]): RecentRun[] {
  return records
    .map(recentRun)
    .filter((run): run is RecentRun => run !== null)
    .sort((left, right) => right.at - left.at)
    .slice(0, RECENT_RUN_LIMIT);
}

/** The latest runs of a rule whose action runs a program, newest first. */
export function EventRecentRuns({ target, eventId }: { target: ContextTarget; eventId: string }) {
  const { api } = useConnectionApi(target.connectionId);
  const activity = useContextEventActivity(api, target, eventId);
  return <section className="event-recent-runs-section">
    <h3>{t("events.recentRuns.title")}</h3>
    <ContextQueryView connectionId={target.connectionId} query={activity}>{(records) => {
      const runs = recentRuns(records);
      if (runs.length === 0) return <p>{t("events.recentRuns.empty")}</p>;
      return <ol className="event-recent-runs">{runs.map((run) => <li key={run.id} className="event-recent-run" data-outcome={run.outcome}>
        <Text as="span" role="metadata" weight="semibold" className="ev-fire-at">{formatTimestamp(run.at)}</Text>
        <Inline as="span" align="center" className={`perdura-text-tag perdura-text-regular ev-outcome is-${run.outcome}`}>{run.label}</Inline>
        {run.line === null ? null : <Text as="span" role="supporting" truncate className="event-recent-run-line" title={run.line}>{run.line}</Text>}
      </li>)}</ol>;
    }}</ContextQueryView>
  </section>;
}
