import { Row } from "@/primitives/StyleUtilities";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import type { OperationOutcomeOutput } from "@/generated/ui/schemas";
import { FlowRowAffordance } from "./FlowRowAffordance";
import type {
  ChannelFlowEventFiringDetailRow,
  ChannelFlowEventFiringRow,
  ChannelFlowFoldedEventFiringsRow,
} from "./flowRow";

// One catalog key per raw `OperationOutcome` member — the backend's own
// snake_case vocabulary (`succeeded`, `timed_out`, …) is not Chinese-UI copy,
// so a reader in the zh-CN locale must reach it through `t()` like every
// other piece of text on this row, never printed verbatim.
const EVENT_OUTCOME_TRANSLATION_KEY: Readonly<Record<OperationOutcomeOutput, TranslationKey>> = {
  succeeded: "chat.flow.eventFiring.outcome.succeeded",
  failed: "chat.flow.eventFiring.outcome.failed",
  timed_out: "chat.flow.eventFiring.outcome.timedOut",
  cancelled: "chat.flow.eventFiring.outcome.cancelled",
  outcome_unknown: "chat.flow.eventFiring.outcome.outcomeUnknown",
};

// A subscription firing, at the moment it happened. States which subscription
// fired (`an_event_firing_appears_where_it_happened`,
// "row_states_owning_subscription: true"); it does not repeat the subscription's
// full configuration, which is the events surface's own knowledge, not this
// row's, and it states nothing the occurrence itself carried — a webhook's
// headers and body are external input, and they are read in the fire's own
// detail by a reader who asked for them, not put in front of one who opened a
// conversation.
//
// Open the committed firing named by this row when detail navigation is available.
function EventFiringDetailRow({
  row,
  onOpenDetail,
}: {
  row: ChannelFlowEventFiringDetailRow;
  onOpenDetail?: () => void;
}) {
  const body = (
    <>
      <small className="flow-event-firing-row-time">{row.sentAtLabel}</small>
      {/* This row is what the term table calls an "event", but the word and its
          permanent `?` are not introduced here any more: `<Term>`'s affordance
          is a button, and this row became one the moment it could be opened —
          HTML forbids the nesting, and a control inside a control is unreachable
          by keyboard in the order a reader expects. The word introduces itself
          on this fire's own detail instead (`DetailTitle`,
          workbench/InspectorDetailLayer.tsx) and in the right column's Wake
          conditions panel (`shell/panels/WakeConditionsPanel.tsx`), rendered by
          the same one `<Term>` in both. */}
      <span className="flow-event-firing-row-label">
        {row.sourceLabel === undefined || row.actionLabel === undefined ? (
          t("chat.flow.eventFiring.label", { subscriptionLabel: row.subscriptionLabel })
        ) : (
          <>
            <span data-event-field="source">{row.sourceLabel}</span>
            {" → "}
            <span data-event-field="action">{row.actionLabel}</span>
          </>
        )}
      </span>
      {row.outcome === null ? null : (
        <span className="flow-event-firing-row-outcome" data-outcome={row.outcome}>
          {"· "}
          {t(EVENT_OUTCOME_TRANSLATION_KEY[row.outcome])}
        </span>
      )}
      {onOpenDetail === undefined ? null : (
        <FlowRowAffordance label={t("chat.flow.eventFiring.openDetailAffordance")} />
      )}
    </>
  );
  if (onOpenDetail === undefined) {
    return (
      <Row align="baseline" gap="tight-normal" className="perdura-text-metadata flow-event-firing-row" data-flow-row-kind="event_firing">
        {body}
      </Row>
    );
  }
  return (
    <Row as={Button} align="baseline" gap="tight-normal"
      className="perdura-text-metadata flow-event-firing-row"
      data-flow-row-kind="event_firing"
      onClick={onOpenDetail}
      variant="row"
    >
      {body}
    </Row>
  );
}

// A recurring subscription's fires, collapsed into one quiet line
// (`foldCadenceFlowEventFirings`, flowRow.ts) — states what fired, how many
// times, and the span between the earliest and most recent fire it stands
// for, never silently. Ported from the prototype's `.fold` (`FoldedCodeRunsRow`
// in `FlowCodeRunRow.tsx` already ports the same two classes for a folded CodeRun
// run); like that row, this one carries no per-firing timestamp and opens
// nothing on click — there is no single firing left to open a detail on.
function FoldedEventFiringsRow({ row }: { row: ChannelFlowFoldedEventFiringsRow }) {
  return (
    <div className="fold" data-flow-row-kind="event_firing">
      <span>
        {t("chat.flow.eventFiring.folded.summary", {
          subscriptionLabel: row.subscriptionLabel,
          count: row.foldedFiringCount,
          start: row.spanStartAtLabel,
          end: row.sentAtLabel,
        })}
      </span>
      <span aria-hidden="true" className="ln" />
    </div>
  );
}

export function FlowEventFiringRow({
  row,
  onOpenDetail,
}: {
  row: ChannelFlowEventFiringRow;
  onOpenDetail?: () => void;
}) {
  if (row.folded) {
    return <FoldedEventFiringsRow row={row} />;
  }
  return <EventFiringDetailRow onOpenDetail={onOpenDetail} row={row} />;
}
