import { Row, Text } from "@/primitives/StyleUtilities";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { DisclosureCaret } from "@/primitives/DisclosureCaret";

/**
 * A run of consecutive Steps has exactly one aggregate status: `"bad"` when
 * any Step in the run failed, `"ok"` otherwise — never a third state, because
 * a StepGroup's own header states one glyph for the whole run
 * (docs/architecture/context-work-review.md's Timeline/Flow convergence
 * note). Shared verbatim by the chat flow's collapsible cluster
 * (`ChannelFlow.tsx`) and by a Timeline block's own miniature header
 * (`timeline.css`'s `.cblk.succeeded`/`.cblk.failed`, which already carry
 * this exact rust/moss split from `blockVisualState` — this type names the
 * same two-way split rather than a third implementation of it).
 */
export type StepGroupStatus = "ok" | "bad";

/** `true` when any Step in a run recorded a failure — the one rule both
 * callers reduce their own Step list through before handing `StepGroupHead` a
 * `status`, so neither can compute "did this run fail" differently. */
export function stepGroupStatus(anyStepFailed: boolean): StepGroupStatus {
  return anyStepFailed ? "bad" : "ok";
}

/**
 * The single glyph+colour pairing for a StepGroup's aggregate status — a
 * moss ✓ or a rust ✗, the same disc `.fs .fm` already draws per Step
 * (`chat.css`), sized for a group header rather than a row. Exported so a
 * Step row inside the group's own body can reuse it too, rather than each
 * caller drawing its own disc.
 */
export function StepGroupStatusIcon({ status }: { status: StepGroupStatus }) {
  return (
    <Row as="span" align="center" aria-hidden="true" className={`step-group-status is-${status}`}>
      {status === "bad" ? "✗" : "✓"}
    </Row>
  );
}

/**
 * The header of "a run of consecutive Steps": aggregate status, Step count,
 * total duration and timestamp, and the one control that opens and closes the
 * run. Collapsed is the run's resting state.
 *
 * It renders the header only. The flow draws each Step of an open run as its
 * own row in its window (`ChannelFlow.tsx`), so a run of thousands of Steps is
 * windowed like any other rows, and whether a run is open is the flow's state
 * per run rather than this element's: a run the reader opened stays open after
 * its header scrolls out of the window and back.
 */
export function StepGroupHead({
  className,
  count,
  metaText,
  onToggle,
  open,
  status,
}: {
  /** Merged with `step-group`, e.g. a caller's own outer class for its own
   * layout concerns. */
  className?: string;
  /** How many Steps this run holds — states "执行 · N 个 Step"/"Execution ·
   * N steps" on the header. */
  count: number;
  /** Right-aligned header text — total measured duration and the group's own
   * timestamp (`chat.flow.step.groupMeta`), already formatted by the caller. */
  metaText: string;
  onToggle: () => void;
  open: boolean;
  status: StepGroupStatus;
}) {
  const resolvedClassName = className ? `step-group ${className}` : "step-group";
  return (
    <div className={open ? `${resolvedClassName} is-open` : resolvedClassName}>
      <Button
        aria-expanded={open}
        className="step-group-head"
        onClick={onToggle}
        variant="row"
      >
        <DisclosureCaret open={open} />
        <StepGroupStatusIcon status={status} />
        <Text role="label" tone="loud" className="step-group-title">
          {t("chat.flow.step.executionCluster", { count })}
        </Text>
        <span className="step-group-spacer" />
        <Text role="metadata" className="step-group-meta">{metaText}</Text>
      </Button>
    </div>
  );
}
