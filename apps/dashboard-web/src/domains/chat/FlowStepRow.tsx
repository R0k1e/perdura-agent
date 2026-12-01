import { Inline } from "@/primitives/StyleUtilities";
import { formatMeasuredWallTime } from "@/domains/workbench/format";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { Code, EnvelopeSimple } from "@phosphor-icons/react";
import { FlowRowAffordance } from "./FlowRowAffordance";
import type { ChannelFlowStepRow, StepChangeClass } from "./flowRow";

const FAILED_STEP_STATUSES: ReadonlySet<string> = new Set(["failed", "error"]);

// One catalog key per class — `t()` requires a literal key, so a runtime
// `StepChangeClass` value resolves through this lookup rather than string-built
// key concatenation.
const CHANGE_CLASS_TRANSLATION_KEY: Readonly<Record<StepChangeClass, TranslationKey>> = {
  variables: "chat.flow.step.changeClass.variables",
  functions: "chat.flow.step.changeClass.functions",
  handles: "chat.flow.step.changeClass.handles",
  operations: "chat.flow.step.changeClass.operations",
};

// The prototype's delta chips (`.dl b.add|.mod|.op|.hnd|.work`) are five
// hand-authored kinds a fixture author picked per mocked line, not a class the
// runtime records. This app's four `StepChangeClass` values are exactly the
// runtime's own additions-by-class fact
// (`StepNamespaceChangeCounts`, packages/perdura/src/perdura/kernel/task/models.py:
// "Per-class Variable/Function/Handle *additions* recorded at commit time — the
// set difference, by public_path, between the generation this Step publishes
// and the generation it succeeds") plus `tool_calls` for Operations. So
// Variables and Functions both port onto the prototype's `add` fill — both are
// counts of newly-bound names, the same fact the prototype's moss chip states
// for entries like "+repro:IntegrationTest" — Handles onto `hnd`, Operations
// onto `op`.
//
// The prototype's other two kinds have nothing to read from real per-Step
// data:
//   - `.mod` (slate, "a tracked value transitioned state", e.g. "~repro:RED")
//     — `StepNamespaceChangeCounts` is an addition count, never a
//     modification count; there is no "how many existing bindings changed"
//     fact recorded anywhere this row can reach.
//   - `.work` (sink grey, a hand-written plan-progress sentence like
//     "8/8 members ready") — no field on `ChannelFlowStepDetailRow` carries a
//     narrative summary; inventing one here would be exactly the "faking it"
//     this task forbids.
// Neither kind is defined in chat.css: an unreachable selector would fail
// `check:dead-style`, and a reachable-but-never-rendered one would just be
// dead weight dressed as fidelity.
const CHANGE_CLASS_CHIP_KIND: Readonly<Record<StepChangeClass, "add" | "hnd" | "op">> = {
  variables: "add",
  functions: "add",
  handles: "hnd",
  operations: "op",
};

// A run of two or more consecutive Steps that recorded no namespace, operation
// or work change (`a_step_that_changed_nothing_is_folded`). States a count,
// never re-enumerates the Steps it stands in for, and opens nothing — there is
// no single Step left to open a detail on. Ported onto the prototype's
// `.fold`, which carries no per-item timestamp either (the collapsed run is
// deliberately the flow's quietest line); `row.sentAtLabel` still exists on
// the row, it is just not one of the facts this line states.
function FoldedStepsRow({ row }: { row: Extract<ChannelFlowStepRow, { folded: true }> }) {
  return (
    <div className="fold" data-flow-row-kind="step">
      <span>
        {t("chat.flow.step.foldedSteps", { count: row.foldedStepCount })}
      </span>
      <span aria-hidden="true" className="ln" />
    </div>
  );
}

// One recorded Step, in full-activity density. Headline states the recorded
// `intent_summary` or its decided absence — never the head call promoted into
// its place (`a_step_row_states_absence_rather_than_substituting`).
//
// `onOpenDetail` is already bound to this row's own destination by the flow
// (`ChannelFlow`, from `flowRowDestination`), so this component decides nothing
// about where the row goes — only whether there is anywhere to go. A host that
// cannot open a detail passes none, and then the row is not a control at all:
// no button, not in the tab order, and no affordance node.
//
// Structure and class names (`fs`/`fm`/`ft`/`fint`/`fcall`/`dl`/`fr`/`frt`/
// `fgo`) are ported from the interaction prototype's `.fs` step row, renamed
// from `flow-step-row-*` because those are exactly the selectors the ported
// CSS in `chat.css` is written against.
function StepDetailRow({
  row,
  onOpenDetail,
  connectsToNextRow,
}: {
  row: Extract<ChannelFlowStepRow, { folded: false }>;
  onOpenDetail?: () => void;
  // Whether another row in this same run follows this one, so the trailing
  // connector line (`.fs::before`) has something to reach toward. `:last-of-type`
  // cannot answer this: this row renders as a `<div>` or a `<button>` depending on
  // `onOpenDetail`, and a run mixes both tags, so "last of its own tag" is not "last
  // of the run". The caller — the one place that iterates the run — states it
  // explicitly instead.
  connectsToNextRow: boolean;
}) {
  const failed = FAILED_STEP_STATUSES.has(row.status);
  // `todo` (the prototype's fourth mark colour, an unstarted Step) has no
  // reachable case here: every Step this row renders already executed.
  const markClass: "done" | "now" | "fail" = failed ? "fail" : row.status === "active" ? "now" : "done";
  const markGlyph = markClass === "fail" ? "✕" : markClass === "now" ? "◐" : "✓";
  // Tier 2 of the prototype's four salience tiers (`.fs.sideeffect`): a Step
  // that produced at least one Operations change reaches outside the session.
  const sideEffect = row.changes.some((change) => change.changeClass === "operations");
  // Reuse, not a second sentence for the same absence: `i18n/domains/workbench.ts`
  // already decided this exact wording under `dataPlane.codeHistoryIntentAbsent`
  // (plan evidence table: "Its absent state is already decided").
  const headline =
    row.intentSummary ?? t("workbench.dataPlane.codeHistoryIntentAbsent");
  const className = `fs ${markClass}${sideEffect ? " sideeffect" : ""}`;
  const body = (
    <>
      <span aria-hidden="true" className={`fm ${markClass}`}>
        {markGlyph}
      </span>
      <span className="ft">
        {/* Headline and head-call read as one line: the row is two lines
            total (this one, then the delta chips below), matching the right
            column's own two stacked figures (sent time, duration) rather than
            outgrowing it. */}
        <span className="fline">
          <Inline as="span" align="center" justify="center"
            aria-label={row.origin === "mailbox" ? "Mailbox wake" : "Code action"}
            className="flow-step-origin"
            data-step-origin={row.origin ?? "code"}
          >
            {row.origin === "mailbox" ? <EnvelopeSimple size={14} /> : <Code size={14} />}
          </Inline>
          <span className="fint" data-headline-absent={row.intentSummary === null ? "true" : undefined}>
            {headline}
          </span>
          {row.headCallLabel === null ? null : <code className="fcall">{row.headCallLabel}</code>}
        </span>
        {row.changes.length === 0 && row.namespaceChangesRecorded ? null : (
          <span className="dl">
            {row.changes.map((change) => (
              <b
                className={CHANGE_CLASS_CHIP_KIND[change.changeClass]}
                data-change-class={change.changeClass}
                // The one class marked distinctly because it reaches outside the
                // session (`external_effect_marked_distinctly`).
                data-external-effect={change.changeClass === "operations" ? "true" : undefined}
                key={change.changeClass}
              >
                {t(CHANGE_CLASS_TRANSLATION_KEY[change.changeClass])}
                {" · "}
                {change.count}
              </b>
            ))}
            {row.namespaceChangesRecorded ? null : (
              // A Step whose record carries no `namespace_change_counts`
              // has no Variables/Functions/Handles counts to state. States that
              // absence explicitly rather than rendering an empty list, which
              // would read as "recorded, and nothing changed" — a different,
              // false claim (`isSilentStepDetailRow`, flowRow.ts).
              <b className="unrecorded" data-change-class="unrecorded">
                {t("chat.flow.step.changeClass.unrecorded")}
              </b>
            )}
          </span>
        )}
      </span>
      <span className="fr">
        <span className="frt">{row.sentAtLabel}</span>
        {row.executionMs === null ? null : <span className="frt">{formatMeasuredWallTime(row.executionMs)}</span>}
        {onOpenDetail === undefined ? null : (
          <FlowRowAffordance label={t("chat.flow.step.openDetailAffordance")} />
        )}
      </span>
    </>
  );
  if (onOpenDetail === undefined) {
    return (
      <div
        className={className}
        data-flow-row-kind="step"
        data-step-connects-to-next={connectsToNextRow ? "true" : undefined}
        data-step-failed={failed ? "true" : undefined}
      >
        {body}
      </div>
    );
  }
  return (
    <Button
      className={className}
      data-flow-row-kind="step"
      data-step-connects-to-next={connectsToNextRow ? "true" : undefined}
      data-step-failed={failed ? "true" : undefined}
      onClick={onOpenDetail}
      variant="row"
    >
      {body}
    </Button>
  );
}

export function FlowStepRow({
  row,
  onOpenDetail,
  connectsToNextRow = false,
}: {
  row: ChannelFlowStepRow;
  onOpenDetail?: () => void;
  // Set by a caller that renders this row as one of a run of adjacent Step
  // rows (`groupAdjacentStepRows`/`.flow-step-cluster` in `ChannelFlow.tsx`),
  // true for every row but the run's last. A row rendered on its own — no run,
  // nothing beneath it to connect to — takes the default and draws no line.
  connectsToNextRow?: boolean;
}) {
  if (row.folded) {
    return <FoldedStepsRow row={row} />;
  }
  return <StepDetailRow connectsToNextRow={connectsToNextRow} onOpenDetail={onOpenDetail} row={row} />;
}
