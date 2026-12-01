import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";
import { ArrowUpRight } from "@phosphor-icons/react";
import type {
  AgentDataPlaneHandleObservation,
  AgentDataPlaneVariableOutput,
  DashboardHandleDiffItemView,
  DashboardVariableAttributionViewOutput,
  DashboardVariableStepRefViewOutput,
} from "@/generated/ui/schemas";
import { Button } from "@/primitives/Button";
import { RecordedOutput } from "@/primitives/RecordedOutput";
import { ListDisclosure } from "@/primitives/ListDisclosure";
import { Term } from "@/primitives/Term";
import { formatByteSize } from "@/primitives/byteSize";
import { tooltip } from "@/primitives/tooltip";
import { t } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n";
import { isWorkItemId } from "@/infra/workItemId";
import { formatMeasuredWallTime, formatRelativeTime } from "./format";
import { HandleStateChips } from "./HandleStateChips";
import { IdentityChip } from "@/primitives/IdentityChip";
import { stepNumber } from "@/infra/stepNumber";

/**
 * How a Data Plane namespace entry reads, on every surface that shows one.
 *
 * The Data Plane page and Step Detail answer different questions — the current
 * snapshot versus the one a Step read — but an entry looks the same on either,
 * and a reader moving between them should not have to re-learn how a Variable,
 * a Function, a Handle or a Work Item reads. This module holds all four kinds:
 * the body that says what one holds and the delta that says how it moved.
 * Variable and Function additionally have a dedicated head that names one.
 *
 * The heads state the head's *content*; the caller supplies the element,
 * because one sits in a `<div>` container and another inside a tree label. Only
 * the fields each head renders are declared, so a caller may pass either the
 * zod input or output form of the generated type.
 */

/**
 * Why a Step's recorded context is not there, in the projection's own vocabulary
 * (`DashboardStepContextUnavailableReason`). Keyed by enum member, so a member added to
 * the contract without a sentence here reads as the contract change it is rather than
 * rendering blank — and no surface can invent a fourth reason of its own. None of the
 * three is retention: a Step that recorded a snapshot stays readable however old it is.
 */
const STEP_CONTEXT_UNAVAILABLE_REASON_KEYS: Readonly<Record<string, TranslationKey>> = {
  agent_prompt_snapshot_not_recorded:
    "workbench.stepDetailInspector.snapshotNotRecordedReason",
  decision_not_requested: "workbench.stepDetailInspector.decisionNotRequestedReason",
  no_step_recorded: "workbench.stepDetailInspector.noStepRecordedReason",
};

/**
 * That reason as one clause, for every surface that reports the absence. The
 * contract lets an unavailable context carry no reason at all, which is an
 * unknown reason rather than no absence — so `null` reads as a clause too.
 */
export function stepContextUnavailableReason(reason: string | null): string {
  if (reason === null) {
    return t("workbench.stepDetailInspector.unknownUnavailableReason");
  }
  return t(
    STEP_CONTEXT_UNAVAILABLE_REASON_KEYS[reason] ??
      "workbench.stepDetailInspector.unknownUnavailableReason",
  );
}

type VariableHeadFields = {
  public_path: string;
  value_type: string;
  estimated_bytes: number;
};

type FunctionHeadFields = {
  public_path: string;
  signature: string;
};

/**
 * How this surface names and reaches a Work Item. `displayName` is the single
 * authority for what a Work Item is called here: its goal wherever the goal is
 * on screen, and the id-derived label only where it is not.
 */
export type WorkItemPresentation = {
  displayName: (workItemId: string) => string;
  onOpen?: (workItemId: string) => void;
};

/**
 * What the sandbox reported about resident variable memory for this Step.
 *
 * `null` is the recorded absence — the same condition that leaves
 * `live_variables` absent, since both come from one `namespace_observation`.
 */
type VariableMemoryFacts = {
  total_bytes: number;
  oversized_resident_bytes: number;
};

export function VariableEntryHead({
  memory,
  variable,
}: {
  memory: VariableMemoryFacts | null;
  variable: VariableHeadFields;
}) {
  return (
    <>
      <strong>{variable.public_path}</strong>
      <Grid as="span" align="center" columns="implicit" gap="normal" className="data-plane-variable-meta">
        <code>{variable.value_type}</code>
        <Text role="metadata" className="data-plane-entry-size">
          {formatByteSize(variable.estimated_bytes)}
        </Text>
        <VariableEntryShare memory={memory} variable={variable} />
        <VariableEntryOversizedMark memory={memory} variable={variable} />
      </Grid>
    </>
  );
}

/** The recorded Variable facts opened beside the namespace ledger. */
export function VariableDetailInspector({
  attribution = null,
  memory,
  observedStepIndex,
  onOpenStep,
  variable,
}: {
  // The Task-wide reverse index's own row for this name (#16). Optional
  // because not every caller of this inspector reaches a scope that carries
  // it: `DashboardVariableAttributionView` is a Task-wide fold, keyed by
  // `public_path`, over `DashboardTaskNamespaceView.variable_attribution` --
  // a caller with no route to that index (or with a row that itself carries
  // `null`, the same absence the projection uses) omits the prop rather than
  // fabricating a row. Never re-derived here: the index is folded once, at
  // the Task scope, from recorded per-Step facts this component never sees.
  attribution?: DashboardVariableAttributionViewOutput | null;
  memory: VariableMemoryFacts | null;
  observedStepIndex: number | null;
  onOpenStep?: (stepId: string) => void;
  variable: AgentDataPlaneVariableOutput;
}) {
  const oversized =
    memory !== null && variable.estimated_bytes >= memory.oversized_resident_bytes;
  // Byte counts and namespace share are not shown here (§below): a reader who
  // sees "2.4 KB" has no action to take on it. What remains is what the Agent
  // flagged (oversized) and where the observation came from (the Step) — an
  // empty block would restate a heading over nothing when neither applies.
  const hasStatistics = oversized || observedStepIndex !== null;
  return (
    <Grid as="section" columns="single" className="task-canvas-card detail-card variable-detail">
      <Grid columns="implicit" gap="0" className="detail-section-stack">
        {hasStatistics ? (
          <div className="detail-section-block">
            <Text role="metadata" weight="regular" className="step-block-label">{t("workbench.dataPlane.variableStatisticsHeading")}</Text>
            <Grid columns="single" gap="normal">
              {oversized ? (
                <Grid columns="implicit" gap="tight" className="detail-definition-row">
                  <span>{t("workbench.dataPlane.variableOversizedLabel")}</span>
                  <strong>{t("workbench.dataPlane.variableOversizedMark")}</strong>
                </Grid>
              ) : null}
              {observedStepIndex === null ? null : (
                <Grid columns="implicit" gap="tight" className="detail-definition-row variable-detail-observation">
                  <span>{t("workbench.dataPlane.variableObservedLabel")}</span>
                  <strong>
                    {t("workbench.dataPlane.variableObservedStepTemplate", {
                      step: stepNumber(observedStepIndex),
                    })}
                  </strong>
                </Grid>
              )}
            </Grid>
          </div>
        ) : null}
        {attribution === null ? null : (
          <VariableAttributionProvenance attribution={attribution} onOpenStep={onOpenStep} />
        )}
        {attribution === null ? null : (
          <VariableAttributionReads attribution={attribution} onOpenStep={onOpenStep} />
        )}
        <VariableMemoryNote memory={memory} />
        <div className="detail-section-block">
          {/* A field label, same slot as the static labels beside it
              (`workbench.dataPlane.variableObservedLabel`, etc.) — the
              affordance only. */}
          <Text role="metadata" weight="regular" className="step-block-label">
            <Term term="value" />
          </Text>
          <RecordedOutput
            className="perdura-text-supporting data-plane-entry-excerpt"
            text={variable.bounded_value_excerpt}
          />
        </div>
      </Grid>
    </Grid>
  );
}

/**
 * How long this name stayed bound, only where both ends of that span were
 * actually recorded: the Step that created it and the Step that removed it.
 * A name still in scope has no recorded end — a Task can still write it, or
 * never touch it again — so no span is computed for it; inventing an end
 * (e.g. "now") would state a duration nothing measured.
 */
function variableAttributionLifespanMs(
  attribution: DashboardVariableAttributionViewOutput,
): number | null {
  const created = attribution.created;
  const removed = attribution.removed;
  if (created === null || created === undefined || removed === null || removed === undefined) {
    return null;
  }
  return (removed.step_started_at - created.step_started_at) * 1000;
}

/**
 * One recorded Step reference as a jump, with the wall-clock instant it
 * happened -- the shape every provenance and read fact below renders through,
 * so a reader learns one presentation for "this happened at a Step, at a
 * time" and reads every fact here with it.
 */
function VariableStepFact({
  labelKey,
  onOpenStep,
  stepRef,
}: {
  labelKey: TranslationKey;
  onOpenStep?: (stepId: string) => void;
  stepRef: DashboardVariableStepRefViewOutput;
}) {
  return (
    <span className="data-plane-entry-provenance-item">
      <StepReferenceChip
        labelKey={labelKey}
        onOpenStep={onOpenStep}
        stepId={stepRef.step_id}
        stepIndex={stepRef.step_seq}
      />
      <Text role="metadata">
        {formatRelativeTime(stepRef.step_started_at)}
      </Text>
    </span>
  );
}

/**
 * Who wrote this name and when, and whether it is still bound.
 *
 * Creation and last write are independent recorded facts (a name created
 * before recorded history began can still carry a later recorded write), so
 * each renders its own row rather than one collapsed into the other. Removal
 * is the one fact with a computable span: only there are both ends of the
 * name's time in scope recorded.
 */
function VariableAttributionProvenance({
  attribution,
  onOpenStep,
}: {
  attribution: DashboardVariableAttributionViewOutput;
  onOpenStep?: (stepId: string) => void;
}) {
  const created = attribution.created;
  const lastWritten = attribution.last_written;
  const removed = attribution.removed;
  const lifespanMs = variableAttributionLifespanMs(attribution);
  return (
    <div className="detail-section-block">
      <Text role="metadata" weight="regular" className="step-block-label">{t("workbench.dataPlane.variableProvenanceHeading")}</Text>
      <Row gap="tight-normal" className="data-plane-entry-provenance">
        {created === null || created === undefined ? (
          <Text role="supporting" className="data-plane-entry-provenance-item variable-attribution-note">
            {t("workbench.dataPlane.variableCreatedBeforeHistoryLabel")}
          </Text>
        ) : (
          <VariableStepFact
            labelKey="workbench.dataPlane.variableCreatedAtStepTemplate"
            onOpenStep={onOpenStep}
            stepRef={created}
          />
        )}
        {lastWritten === null || lastWritten === undefined ? (
          <Text role="supporting" className="data-plane-entry-provenance-item variable-attribution-note">
            {t("workbench.dataPlane.variableNoRecordedWriteLabel")}
          </Text>
        ) : (
          <>
            <VariableStepFact
              labelKey="workbench.dataPlane.variableLastWrittenAtStepTemplate"
              onOpenStep={onOpenStep}
              stepRef={lastWritten}
            />
            {attribution.write_step_count <= 1 ? null : (
              <Text role="metadata" className="data-plane-entry-provenance-item variable-attribution-meta">
                {t("workbench.dataPlane.variableWriteCountTemplate", {
                  count: attribution.write_step_count,
                })}
              </Text>
            )}
          </>
        )}
        {removed === null || removed === undefined ? (
          <Text role="supporting" className="data-plane-entry-provenance-item variable-attribution-note">
            {t("workbench.dataPlane.variableStillInScopeLabel")}
          </Text>
        ) : (
          <>
            <VariableStepFact
              labelKey="workbench.dataPlane.variableRemovedAtStepTemplate"
              onOpenStep={onOpenStep}
              stepRef={removed}
            />
            {lifespanMs === null ? null : (
              <Text role="metadata" className="data-plane-entry-provenance-item variable-attribution-meta">
                {t("workbench.dataPlane.variableLifespanTemplate", {
                  duration: formatMeasuredWallTime(lifespanMs),
                })}
              </Text>
            )}
          </>
        )}
      </Row>
    </div>
  );
}

// Keep the five latest reads visible beside the full-list action.
const RECENT_READ_STEP_LIMIT = 5;

/**
 * Every Step this name's recorded read-tracking observed reading it, most
 * recent first, with the coverage limit stated once rather than left for a
 * reader to discover by absence: `read_steps` is subscript reads only
 * (`ns[name]`), so a name this section is silent about may still have been
 * read through `dict.get`/`in`/`.items()`, which the sandbox's read-tracking
 * cannot see (see `DashboardVariableAttributionView.read_steps`).
 */
function VariableAttributionReads({
  attribution,
  onOpenStep,
}: {
  attribution: DashboardVariableAttributionViewOutput;
  onOpenStep?: (stepId: string) => void;
}) {
  // Contract-ordered oldest-first (`DashboardVariableAttributionView.read_steps`
  // is validated strictly increasing by `step_seq`); reversed once here so
  // every consumer below reads most-recent-first without re-sorting.
  const mostRecentFirst = [...attribution.read_steps].reverse();
  const recent = mostRecentFirst.slice(0, RECENT_READ_STEP_LIMIT);
  const readRows = (steps: typeof mostRecentFirst) => <Row gap="tight-normal" className="data-plane-entry-provenance">
    {steps.map(stepRef => <VariableStepFact
      key={stepRef.step_id}
      labelKey="workbench.dataPlane.variableObservedStepTemplate"
      onOpenStep={onOpenStep}
      stepRef={stepRef}
    />)}
  </Row>;
  return (
    <div className="detail-section-block">
      <Text role="metadata" weight="regular"
        className="step-block-label"
        {...tooltip(t("workbench.dataPlane.variableReadCoverageNote"), "top")}
      >
        {t("workbench.dataPlane.variableReadsHeading")}
      </Text>
      {mostRecentFirst.length === 0 ? (
        <Text as="p" role="supporting" className="variable-attribution-note">
          {t("workbench.dataPlane.variableNoRecordedReadsLabel")}
        </Text>
      ) : (
        <>
          <Text as="p" role="supporting" className="variable-attribution-note">
            {t("workbench.dataPlane.variableReadStepCountTemplate", {
              count: mostRecentFirst.length,
            })}
          </Text>
          {readRows(recent)}
          {mostRecentFirst.length <= RECENT_READ_STEP_LIMIT ? null : (
            <ListDisclosure count={mostRecentFirst.length - RECENT_READ_STEP_LIMIT}>
              {readRows(mostRecentFirst.slice(RECENT_READ_STEP_LIMIT))}
            </ListDisclosure>
          )}
        </>
      )}
    </div>
  );
}

/**
 * How much of what this Task holds in variables is this one.
 *
 * Arithmetic on two figures the projection already states, done where it is
 * read: `estimated_bytes` over `total_bytes`. Projecting the quotient would be
 * a second authority over a number neither side measures.
 */
function VariableEntryShare({
  memory,
  variable,
}: {
  memory: VariableMemoryFacts | null;
  variable: VariableHeadFields;
}) {
  if (memory === null || memory.total_bytes === 0) {
    return null;
  }
  // One decimal, so a variable that holds a fraction of a percent still reads
  // as present rather than rounding to nothing.
  const percent = Math.round((variable.estimated_bytes / memory.total_bytes) * 1000) / 10;
  return (
    <Text role="metadata"
      className="data-plane-entry-share"
      {...tooltip(
        t("workbench.dataPlane.variableShareTooltipTemplate", {
          percent,
          total: formatByteSize(memory.total_bytes),
        }),
        "top",
      )}
    >
      {t("workbench.dataPlane.variableSharePercentTemplate", { percent })}
    </Text>
  );
}

/**
 * A single value the Agent's own `[Variables]` section advises externalizing.
 *
 * The threshold bounds one variable. The comparison happens here because the
 * threshold is stated and the size beside it is stated, so a projected verdict
 * would restate both.
 */
function VariableEntryOversizedMark({
  memory,
  variable,
}: {
  memory: VariableMemoryFacts | null;
  variable: VariableHeadFields;
}) {
  if (memory === null || variable.estimated_bytes < memory.oversized_resident_bytes) {
    return null;
  }
  return (
    <span
      className="data-plane-entry-oversized"
      {...tooltip(
        t("workbench.dataPlane.variableOversizedTooltipTemplate", {
          threshold: formatByteSize(memory.oversized_resident_bytes),
        }),
        "top",
      )}
    >
      {t("workbench.dataPlane.variableOversizedMark")}
    </span>
  );
}

/** What the Task holds in variables. */
export function VariableMemoryNote({ memory }: { memory: VariableMemoryFacts | null }) {
  if (memory === null) {
    return null;
  }
  return (
    <Grid columns="single" gap="tight" className="data-plane-variable-memory">
      <Cluster as="p" align="baseline" className="data-plane-variable-memory-line">
        <span className="data-plane-variable-memory-total">
          {t("workbench.dataPlane.variableMemoryTotalTemplate", {
            size: formatByteSize(memory.total_bytes),
          })}
        </span>
      </Cluster>
    </Grid>
  );
}

export function FunctionEntryHead({ fn }: { fn: FunctionHeadFields }) {
  // `signature` carries the parameter list alone; the Agent reads the two
  // joined (`agent_prompt_rendering.py` writes `public_path` then `signature`),
  // so a reader here sees the same call the Agent did.
  return (
    <code>
      {fn.public_path}
      {fn.signature}
    </code>
  );
}

type FunctionProvenanceFields = {
  created_step_id: string;
  last_modified_step_id: string;
};

/**
 * A jump to one recorded Step, worded by `labelKey`. The one place this
 * codebase turns a Step id into a clickable chip -- `FunctionProvenanceLink`
 * (resolving the index through the Timeline) and `VariableStepFact`
 * (reading an index the fact itself already carries) both render through
 * this rather than each drawing its own `Button`.
 */
function StepReferenceChip({
  labelKey,
  onOpenStep,
  stepId,
  stepIndex,
}: {
  labelKey: TranslationKey;
  onOpenStep?: (stepId: string) => void;
  stepId: string;
  stepIndex: number | undefined;
}) {
  return (
    <Button
      variant="chip"
      className="work-item-ref"
      onClick={() => onOpenStep?.(stepId)}
      disabled={onOpenStep === undefined}
    >
      {t(labelKey, { step: stepIndex === undefined ? stepId : stepNumber(stepIndex) })}
      <ArrowUpRight size={12} weight="bold" />
    </Button>
  );
}

/**
 * The recorded Step timeline a Function's provenance is read against.
 */
function FunctionProvenanceLink({
  labelKey,
  onOpenStep,
  stepIndexOf,
  stepId,
}: {
  labelKey: TranslationKey;
  onOpenStep?: (stepId: string) => void;
  stepIndexOf: (stepId: string) => number | undefined;
  stepId: string;
}) {
  return (
    <span className="data-plane-entry-provenance-item">
      <StepReferenceChip
        labelKey={labelKey}
        onOpenStep={onOpenStep}
        stepId={stepId}
        stepIndex={stepIndexOf(stepId)}
      />
    </span>
  );
}

/**
 * Where a Function came from.
 *
 * Both Steps always open: the Dashboard reads `canonical_code`, a Task-level
 * projection that the runtime's Code History retention does not bound.
 */
export function FunctionEntryProvenance({
  fn,
  onOpenStep,
  stepIndexOf,
}: {
  fn: FunctionProvenanceFields;
  onOpenStep?: (stepId: string) => void;
  stepIndexOf: (stepId: string) => number | undefined;
}) {
  const sameStep = fn.created_step_id === fn.last_modified_step_id;
  return (
    <Row gap="tight-normal" className="data-plane-entry-provenance">
      <FunctionProvenanceLink
        labelKey={
          sameStep
            ? "workbench.stepDetailInspector.functionDefinedAtStepTemplate"
            : "workbench.stepDetailInspector.functionCreatedAtStepTemplate"
        }
        onOpenStep={onOpenStep}
        stepIndexOf={stepIndexOf}
        stepId={fn.created_step_id}
      />
      {sameStep ? null : (
        <FunctionProvenanceLink
          labelKey="workbench.stepDetailInspector.functionLastModifiedAtStepTemplate"
          onOpenStep={onOpenStep}
          stepIndexOf={stepIndexOf}
          stepId={fn.last_modified_step_id}
        />
      )}
    </Row>
  );
}

export function HandleObservationPreview({
  handleType,
  observedStepIdx,
  publicPath,
  state,
}: {
  handleType: string;
  observedStepIdx?: number;
  publicPath: string;
  state: {
    reference: string;
    result: string | null;
    session: string | null;
  };
}) {
  return (
    <Grid as="span" columns="implicit" gap="tight-normal" className="handle-observation-preview">
      <strong className="handle-observation-path">{publicPath}</strong>
      <span className="handle-observation-type">{handleType}</span>
      <HandleStateChips state={state} />
      {observedStepIdx === undefined ? null : (
        <small className="handle-observation-step">
          {t("workbench.taskCanvas.observedAtStepTemplate", { stepIdx: observedStepIdx })}
        </small>
      )}
    </Grid>
  );
}

function WorkItemChip({
  className,
  workItemId,
  workItem,
}: {
  className: string;
  workItemId: string;
  workItem: WorkItemPresentation;
}) {
  return (
    <Button
      variant="row"
      className={className}
      onClick={() => workItem.onOpen?.(workItemId)}
      disabled={workItem.onOpen === undefined}
      {...tooltip(workItemId, "top")}
    >
      <span className="step-work-item-context-goal">{workItem.displayName(workItemId)}</span>
      <IdentityChip copyable={false} value={workItemId} />
      <ArrowUpRight size={12} weight="bold" />
    </Button>
  );
}

// One field observed on a Handle, reduced to whether it changed between the
// previous and current recorded observation. `raw` is kept alongside the
// display `text` so the renderer can recognize a work-item reference without
// re-deriving it from a stringified value.
type HandleFieldValue = { raw: unknown; text: string };
type HandleFieldEntry =
  | { label: string; kind: "changed"; previous: HandleFieldValue; current: HandleFieldValue }
  | { label: string; kind: "added"; value: HandleFieldValue }
  | { label: string; kind: "removed"; value: HandleFieldValue };

function formatFieldValue(raw: unknown): HandleFieldValue {
  return { raw, text: typeof raw === "string" ? raw : JSON.stringify(raw) };
}

function diffScalarField(
  entries: HandleFieldEntry[],
  label: string,
  previousRaw: unknown,
  currentRaw: unknown,
  previousPresent: boolean,
  currentPresent: boolean,
): void {
  if (!previousPresent && !currentPresent) {
    return;
  }
  if (previousPresent && !currentPresent) {
    entries.push({ label, kind: "removed", value: formatFieldValue(previousRaw) });
    return;
  }
  if (!previousPresent && currentPresent) {
    entries.push({ label, kind: "added", value: formatFieldValue(currentRaw) });
    return;
  }
  if (previousRaw === currentRaw) {
    return;
  }
  entries.push({
    label,
    kind: "changed",
    previous: formatFieldValue(previousRaw),
    current: formatFieldValue(currentRaw),
  });
}

// A capability the handle does not declare has no state to show. Absent is not
// the same as unset: rendering it would name a lifecycle this handle lacks.
function diffCapabilityState(
  entries: HandleFieldEntry[],
  label: string,
  previousRaw: string | null | undefined,
  currentRaw: string | null | undefined,
): void {
  diffScalarField(
    entries,
    label,
    previousRaw,
    currentRaw,
    previousRaw !== null && previousRaw !== undefined,
    currentRaw !== null && currentRaw !== undefined,
  );
}

function diffObjectFields(
  entries: HandleFieldEntry[],
  prefix: string,
  previousObject: Record<string, unknown> | undefined,
  currentObject: Record<string, unknown> | undefined,
): void {
  const previousKeys = previousObject ?? {};
  const currentKeys = currentObject ?? {};
  const keys = Array.from(
    new Set([...Object.keys(previousKeys), ...Object.keys(currentKeys)]),
  ).sort();
  for (const key of keys) {
    diffScalarField(
      entries,
      `${prefix}.${key}`,
      previousKeys[key],
      currentKeys[key],
      Object.hasOwn(previousKeys, key),
      Object.hasOwn(currentKeys, key),
    );
  }
}

/**
 * Reduces two recorded Handle observations to only the fields that changed
 * (structured before/after values only for changed rows). `previous`/`current`
 * absent entirely (a whole added/removed
 * Handle) naturally yields every field as "added"/"removed", since there is
 * nothing on the missing side to compare against.
 *
 * `capabilityStates` selects whether the three typed states join the field
 * list. A diff needs them — `open` becoming `crashed` is the whole story of
 * that row. A current observation renders them as chips instead, and only the
 * ones that ask for an action. The recorded `summary` is never a field here:
 * it is a mechanical join of the same three states.
 */
function diffHandleFields(
  previous: AgentDataPlaneHandleObservation | null | undefined,
  current: AgentDataPlaneHandleObservation | null | undefined,
  { capabilityStates }: { capabilityStates: boolean },
): HandleFieldEntry[] {
  const entries: HandleFieldEntry[] = [];
  diffScalarField(
    entries,
    "handle_type",
    previous?.handle_type,
    current?.handle_type,
    previous !== null && previous !== undefined,
    current !== null && current !== undefined,
  );
  diffScalarField(
    entries,
    "lifecycle_kind",
    previous?.lifecycle_kind,
    current?.lifecycle_kind,
    previous !== null && previous !== undefined,
    current !== null && current !== undefined,
  );
  if (capabilityStates) {
    diffScalarField(
      entries,
      "reference",
      previous?.state.reference,
      current?.state.reference,
      previous !== null && previous !== undefined,
      current !== null && current !== undefined,
    );
    diffCapabilityState(entries, "session", previous?.state.session, current?.state.session);
    diffCapabilityState(entries, "result", previous?.state.result, current?.state.result);
  }
  diffObjectFields(entries, "identity", previous?.state.identity, current?.state.identity);
  diffObjectFields(entries, "details", previous?.state.details, current?.state.details);
  return entries;
}

function HandleFieldValueView({
  value,
  workItem,
}: {
  value: HandleFieldValue;
  workItem: WorkItemPresentation;
}) {
  if (typeof value.raw === "string" && isWorkItemId(value.raw)) {
    return (
      <WorkItemChip
        className="step-work-item-context step-handle-field-work-item"
        workItem={workItem}
        workItemId={value.raw}
      />
    );
  }
  return <>{value.text}</>;
}

function HandleFieldRow({
  field,
  plain,
  workItem,
}: {
  field: HandleFieldEntry;
  plain: boolean;
  workItem: WorkItemPresentation;
}) {
  if (plain) {
    const value = field.kind === "changed" ? field.current : field.value;
    return (
      <div className="step-handle-field-row">
        <span className="step-handle-field-name">{field.label}</span>
        <span className="step-handle-field-value">
          <HandleFieldValueView value={value} workItem={workItem} />
        </span>
      </div>
    );
  }
  return (
    <div className={`step-handle-field-row is-${field.kind}`}>
      <span className="step-handle-field-name">{field.label}</span>
      <span className="step-handle-field-value">
        {field.kind === "changed" ? (
          <>
            <span className="is-previous">
              <HandleFieldValueView value={field.previous} workItem={workItem} />
            </span>
            {" → "}
            <span className="is-current">
              <HandleFieldValueView value={field.current} workItem={workItem} />
            </span>
          </>
        ) : (
          <HandleFieldValueView value={field.value} workItem={workItem} />
        )}
      </span>
    </div>
  );
}

function HandleFieldList({
  fields,
  plain,
  workItem,
}: {
  fields: readonly HandleFieldEntry[];
  plain: boolean;
  workItem: WorkItemPresentation;
}) {
  return (
    <Grid align="baseline" columns="implicit" className="step-handle-field-list">
      {fields.map((field) => (
        <HandleFieldRow field={field} key={field.label} plain={plain} workItem={workItem} />
      ))}
    </Grid>
  );
}

/**
 * What one changed Handle moved to: its observation, then its fields compared.
 * A whole added or removed Handle has no counterpart to compare against, so its
 * fields read plainly rather than each one recoloured as added or removed.
 */
export function HandleDeltaDetail({ item, workItem }: { item: DashboardHandleDiffItemView; workItem: WorkItemPresentation }) {
  const observation = item.current ?? item.previous;
  return (
    <>
      {observation === undefined || observation === null ? null : (
        <HandleObservationPreview
          handleType={observation.handle_type}
          publicPath={observation.public_path}
          state={{ reference: observation.state.reference, result: observation.state.result ?? null, session: observation.state.session ?? null }}
        />
      )}
      <HandleFieldList fields={diffHandleFields(item.previous, item.current, { capabilityStates: true })} plain={item.kind !== "changed"} workItem={workItem} />
    </>
  );
}
