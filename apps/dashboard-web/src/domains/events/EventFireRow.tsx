import { Cluster, Grid, Inline, Text } from "@/primitives/StyleUtilities";
import type { EventFiredViewOutput } from "@/generated/ui/schemas";
import { CodeBlock } from "@/primitives/CodeBlock";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { t } from "@/infra/i18n/t";
import { shortId } from "@/infra/shortId";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { outcomeClassOf, outcomeLabel } from "./eventsFormat";
import type { EventActivity } from "./eventsFormat";

type EventOccurrence = EventFiredViewOutput["occurrence"];


function describeOccurrence(item: EventActivity): string | null {
  if ("rejection" in item) return item.rejection;
  if ("unreadable" in item) return t("events.fireTimeline.unreadable", { record: item.unreadable.key });
  const execution = item.execution;
  if (execution.kind === "wake") return t("events.fireTimeline.agentWoken");
  if (execution.error != null) return t("events.fireTimeline.codeFailed", { error: execution.error });
  return execution.phase === "settled" ? t("events.fireTimeline.codeSettled") : t("events.fireTimeline.codeRunning");
}

/**
 * How many characters of a recorded occurrence this surface will render.
 *
 * A webhook body is external input of unbounded size: the provider decides how
 * many bytes arrive, and the browser would otherwise serialize and lay out all
 * of them inside a disclosure a reader opened to see "what came in". This is the
 * one budget over that text; the recorded activity remains the authority for the
 * payload itself.
 */
const OCCURRENCE_CHARACTER_BUDGET = 20_000;

/**
 * The recorded occurrence as text, bounded, or the stated reason there is none.
 *
 * Three separate facts, each with its own outcome:
 *
 *  - Serialization can fail. `JSON.stringify` throws on a cycle and on a BigInt,
 *    and returns `undefined` for a bare `undefined`. A parsed HTTP body cannot
 *    be any of those, but "cannot" is an argument about a producer, not a
 *    guarantee this renderer holds, so the failure is caught and stated rather
 *    than crashing the detail that was opened to read it.
 *  - Length is bounded. A payload over the budget is cut and carries its own
 *    omission marker, exactly like a cut `args_excerpt` in CodeRun Detail: the
 *    result is deliberately not parseable JSON, because a cut object dressed up
 *    as a whole one is the more dangerous of the two.
 *  - Encoding is already settled before this point. The value reached the client
 *    as parsed JSON, so it is a JavaScript string — bytes that were not valid
 *    UTF-8 never became one. `JSON.stringify` is well-formed (ES2019): a lone
 *    surrogate left in such a string is emitted as its `\uXXXX` escape rather
 *    than as an unpaired code unit.
 *
 * Escaping is structural and needs no rule here: the text goes to `CodeBlock`,
 * which renders it as React text nodes and hast-derived elements. No surface in
 * this application sets raw HTML.
 */
export function boundedOccurrenceText(value: unknown): {
  text: string;
  truncated: boolean;
} | null {
  let serialized: string | undefined;
  try {
    serialized = JSON.stringify(value, null, 2);
  } catch {
    return null;
  }
  if (serialized === undefined) {
    return null;
  }
  if (serialized.length <= OCCURRENCE_CHARACTER_BUDGET) {
    return { text: serialized, truncated: false };
  }
  return {
    text: `${serialized.slice(0, OCCURRENCE_CHARACTER_BUDGET)}\n${t("events.payload.truncated", {
      omitted: serialized.length - OCCURRENCE_CHARACTER_BUDGET,
    })}`,
    truncated: true,
  };
}

/**
 * What arrived, in one line, without rendering any of it.
 *
 * A webhook's headers and body are attacker-influenced external input. Stating
 * their shape — which endpoint, which event name, how many headers, how large
 * the body is — answers "is this the delivery I am looking for" without putting
 * a single byte of the delivery on screen. The bytes themselves are one click
 * away, in the disclosure below, for the reader who asks for them.
 */
function occurrenceSummary(occurrence: EventOccurrence): string | null {
  if ("endpoint_id" in occurrence) {
    const payload = boundedOccurrenceText(occurrence.payload);
    return t("events.fireTimeline.webhookSummary", {
      endpoint: shortId(occurrence.endpoint_id),
      eventName: occurrence.event_name,
      headers: occurrence.headers.length,
      characters: payload === null ? 0 : payload.text.length,
    });
  }
  if ("path" in occurrence) {
    return t("events.fireTimeline.fileSummary", {
      change: occurrence.change,
      path: occurrence.path,
    });
  }
  if ("schedule_id" in occurrence) {
    return t("events.fireTimeline.timerSummary", {
      schedule: shortId(occurrence.schedule_id),
      ordinal: occurrence.fire_ordinal,
    });
  }
  return null;
}

/**
 * One committed fire, foregrounded: when it occurred, how it ended, what it
 * started, what arrived, and — behind a disclosure — every identifier and byte
 * the activity recorded.
 *
 * This is the single renderer of a fire. The Events surface draws its
 * subscription's fire list with it, and the `event_firing` detail layer draws
 * the one fire a flow row named with it. A second renderer for the same content
 * would be two accounts of one recorded fact.
 */
export function EventFireRow({ item }: { item: EventActivity }) {
  const outcome = outcomeClassOf(item);
  const description = describeOccurrence(item);
  const summary = "rejection" in item || "unreadable" in item ? null : occurrenceSummary(item.occurrence);
  const payload = boundedOccurrenceText(item);
  return (
    <Grid columns="single" gap="tight" className="ev-fire">
      <Cluster className="ev-fire-head">
        {"unreadable" in item ? null : <Text as="strong" role="metadata" weight="semibold" className="ev-fire-at">{formatAbsoluteInstant(item.occurred_at)}</Text>}
        <Inline as="span" align="center" className={`perdura-text-tag perdura-text-regular ${`ev-outcome is-${outcome}`}`}>{outcomeLabel(item)}</Inline>
        {description === null ? null : <Text role="supporting" className="ev-fire-text">{description}</Text>}

      </Cluster>
      {summary === null ? null : <Text as="p" role="metadata" className="ev-fire-occurrence">{summary}</Text>}
      {/* Every identifier this occurrence carries lives here and nowhere above:
          a reader tracing one needs it whole, and a reader reading the surface
          never needs it at all. */}
      <DisclosurePanel className="ev-fire-payload" summary={t("events.payload.defaultTitle")}>
        {payload === null ? (
          <Text as="p" role="supporting">{t("events.payload.unavailable")}</Text>
        ) : (
          <CodeBlock code={payload.text} language={payload.truncated ? undefined : "json"} />
        )}
      </DisclosurePanel>
    </Grid>
  );
}
