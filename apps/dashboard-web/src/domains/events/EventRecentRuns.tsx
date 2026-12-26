import { Inline, Text } from "@/primitives/StyleUtilities";
import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { ContextQueryView } from "@/domains/personal/ContextQueryView";
import { t } from "@/infra/i18n/t";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { OutcomeClass, outcomeClassOf, outcomeLabel } from "./eventsFormat";
import type { EventActivity } from "./eventsFormat";
import { useContextEventActivity } from "./eventsQueries";

const RECENT_RUN_LIMIT = 5;
/** Occurrences read for them: an arrival its rule refused is one and ran nothing. */
const READ_LIMIT = 50;

type RecentRun = Readonly<{ id: string; at: number | null; outcome: OutcomeClass; label: string; line: string | null }>;

function firstLine(text: string | null | undefined): string | null {
  return text?.split("\n").map((line) => line.trim()).find((line) => line !== "") ?? null;
}

/**
 * One fire that ran the rule's function, as a run: when, how it ended, and the
 * first line of what went wrong. A damaged record only says that it is one.
 */
function recentRun(item: EventActivity): RecentRun | null {
  if ("unreadable" in item) return { id: item.activity_id, at: null, outcome: outcomeClassOf(item), label: outcomeLabel(item), line: t("events.fireTimeline.unreadable", { record: item.unreadable.key }) };
  if ("rejection" in item || item.execution.kind !== "code") return null;
  return { id: item.activity_id, at: item.occurred_at, outcome: outcomeClassOf(item), label: outcomeLabel(item), line: firstLine(item.execution.error) };
}

export function recentRuns(records: readonly EventActivity[]): RecentRun[] {
  return records
    .map(recentRun)
    .filter((run): run is RecentRun => run !== null)
    // A run without a time keeps its place behind the one recorded after it.
    .reduce<{ run: RecentRun; at: number }[]>((placed, run) => [...placed, { run, at: run.at ?? placed.at(-1)?.at ?? Infinity }], [])
    .sort((left, right) => left.at === right.at ? 0 : right.at - left.at)
    .map(({ run }) => run)
    .slice(0, RECENT_RUN_LIMIT);
}

/** The latest runs of a rule whose action runs a function, newest first. */
export function EventRecentRuns({ target, eventId }: { target: ContextTarget; eventId: string }) {
  const { api } = useConnectionApi(target.connectionId);
  const activity = useContextEventActivity(api, target, eventId, { limit: READ_LIMIT });
  return <section className="event-recent-runs-section">
    <h3>{t("events.recentRuns.title")}</h3>
    <ContextQueryView connectionId={target.connectionId} query={activity}>{(records) => {
      const runs = recentRuns(records);
      if (runs.length === 0) return <p>{t("events.recentRuns.empty")}</p>;
      return <ol className="event-recent-runs">{runs.map((run) => <li key={run.id} className="event-recent-run" data-outcome={run.outcome}>
        {run.at === null ? null : <Text as="span" role="metadata" weight="semibold" className="ev-fire-at">{formatAbsoluteInstant(run.at)}</Text>}
        <Inline as="span" align="center" className={`perdura-text-tag perdura-text-regular ev-outcome is-${run.outcome}`}>{run.label}</Inline>
        {run.line === null ? null : <Text as="span" role="supporting" truncate className="event-recent-run-line" title={run.line}>{run.line}</Text>}
      </li>)}</ol>;
    }}</ContextQueryView>
  </section>;
}
