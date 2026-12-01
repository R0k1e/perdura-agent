import type {
  DashboardRunStepView,
  DashboardStepFullContextView,
  DashboardStepWakeTriggerView,
  DashboardStepWorkItemTransitionView,
  DashboardHandleDiffItemView,
  RunPhase,
} from "@/generated/ui/schemas";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { stepNumber } from "@/infra/stepNumber";
import type { StatusTone } from "@/primitives/StatusDot";
import { stepDotTone } from "./format";
import { workItemPhaseLabel } from "./workItemBucket";

export type StepChangeKind = "added" | "changed" | "removed";

/** One thing a Step changed, in the one row shape every kind of entry reads in. */
export type StepChange = Readonly<{
  key: string;
  kind: StepChangeKind;
  name: string;
  typeLabel: string | null;
  previous: string | null;
  current: string | null;
  noise: boolean;
  source:
    | { kind: "variable"; handle?: undefined }
    | { kind: "handle"; handle: DashboardHandleDiffItemView }
    | { kind: "work"; workItemId: string; handle?: DashboardHandleDiffItemView };
}>;

// Runtime scaffolding a Step leaves behind: an import, a compiled pattern, an
// open stream. A reader opens a Step for what its work produced, so these keep
// their place in the list but follow everything else.
const NOISE_TYPE_LABELS: ReadonlySet<string> = new Set(["module", "type", "textiowrapper", "match", "pattern"]);

function isNoise(name: string, typeLabel: string): boolean {
  return NOISE_TYPE_LABELS.has(typeLabel.toLowerCase()) || name.split(".").at(-1)?.startsWith("_") === true;
}

// `DashboardWorkTransitionKind` mapped to its mark. A transition that puts
// something into the plan is an addition, one that takes it out is a removal,
// and everything else moved a Work Item that was already there.
const WORK_TRANSITION_KINDS: Readonly<Record<string, StepChangeKind>> = {
  created: "added",
  ref_added: "added",
  dependency_added: "added",
  cancelled: "removed",
  ref_removed: "removed",
  dependency_removed: "removed",
};

type HandleObservation = NonNullable<DashboardHandleDiffItemView["current"]>;

// A Work Item's goal and phase, as a Handle holding it recorded them.
function workItemFacts(observation: HandleObservation | null | undefined) {
  const state = observation?.state;
  if (state?.kind !== "work_item") return null;
  const workItemId: unknown = state.identity?.["work_item_id"];
  const goal: unknown = state.details?.["goal"];
  const phase: unknown = state.details?.["phase"];
  return typeof workItemId === "string" ? { workItemId, goal: typeof goal === "string" ? goal : null, phase: typeof phase === "string" ? phase : null } : null;
}

/** The goal of every Work Item a Handle in this Step's context recorded. */
export function recordedWorkItemGoals(context: Pick<DashboardStepFullContextView, "handles_diff" | "live_handles"> | null): ReadonlyArray<readonly [string, string]> {
  const observations = [...(context?.live_handles ?? []), ...(context?.handles_diff?.items ?? []).flatMap((item) => [item.previous, item.current])];
  return observations.flatMap((observation) => {
    const facts = workItemFacts(observation);
    return facts === null || facts.goal === null ? [] : [[facts.workItemId, facts.goal] as const];
  });
}

function stateFieldText(value: unknown): string {
  return typeof value === "string" ? value : value === null || value === undefined ? "-" : JSON.stringify(value);
}

// The fields a Handle's state changed in, excluding the summary, which is one fixed line per Handle type.
function changedStateFields(item: DashboardHandleDiffItemView): ReadonlyArray<readonly [string, unknown, unknown]> {
  const previous = item.previous?.state;
  const current = item.current?.state;
  const details = (state: typeof previous): Readonly<Record<string, unknown>> => state?.details ?? {};
  const keys = [...new Set([...Object.keys(details(previous)), ...Object.keys(details(current))])];
  return [
    ["reference", previous?.reference, current?.reference] as const,
    ["session", previous?.session, current?.session] as const,
    ["result", previous?.result, current?.result] as const,
    ...keys.map((key) => [key, details(previous)[key], details(current)[key]] as const),
  ].filter(([, before, after]) => JSON.stringify(before) !== JSON.stringify(after));
}

function handleChange(item: DashboardHandleDiffItemView): StepChange {
  const fields = item.kind === "changed" ? changedStateFields(item) : [];
  const generic = (item.current ?? item.previous)?.state.summary ?? null;
  return {
    key: `handle:${item.public_path}`,
    kind: item.kind,
    name: item.public_path,
    typeLabel: (item.current ?? item.previous)?.handle_type ?? null,
    previous: item.kind === "added" || fields.length === 0 ? null : fields.map(([name, before]) => `${name}: ${stateFieldText(before)}`).join(", "),
    current: fields.length === 0 ? generic : fields.map(([name, , after]) => `${name}: ${stateFieldText(after)}`).join(", "),
    noise: false,
    source: { kind: "handle", handle: item },
  };
}

// A Handle whose only news is the phase its Work Item moved to restates that item's transition.
const PHASE_FIELDS: ReadonlySet<string> = new Set(["phase", "availability"]);

function restatedTransition(item: DashboardHandleDiffItemView, transitions: readonly DashboardStepWorkItemTransitionView[]) {
  const facts = workItemFacts(item.current ?? item.previous);
  if (facts === null || !changedStateFields(item).every(([name]) => PHASE_FIELDS.has(name))) return null;
  return transitions.filter((transition) => transition.work_item_id === facts.workItemId).at(-1) ?? null;
}

function phaseMove(item: DashboardHandleDiffItemView): string | null {
  const before = workItemFacts(item.previous)?.phase ?? null;
  const after = workItemFacts(item.current)?.phase ?? null;
  if (before === null || after === null || before === after) return null;
  const label = (phase: string) => workItemPhaseLabel({ phase, wait: null });
  return `${label(before)} → ${label(after)}`;
}

/** Every recorded change of one Step, with noise last and recorded order otherwise. */
export function stepChanges(
  context: Pick<DashboardStepFullContextView, "variables_diff" | "handles_diff"> | null,
  transitions: readonly DashboardStepWorkItemTransitionView[],
  describeTransition: (transition: DashboardStepWorkItemTransitionView) => Pick<StepChange, "name" | "current">,
): readonly StepChange[] {
  const variables: StepChange[] = (context?.variables_diff?.items ?? []).map((item) => ({
    key: `variable:${item.public_path}`,
    kind: item.kind,
    name: item.public_path,
    typeLabel: item.type_label,
    previous: item.previous_excerpt === item.current_excerpt ? null : item.previous_excerpt ?? null,
    current: item.current_excerpt ?? null,
    noise: isNoise(item.public_path, item.type_label),
    source: { kind: "variable" },
  }));
  const handleItems = context?.handles_diff?.items ?? [];
  const restating = new Map(handleItems.flatMap((item) => {
    const transition = restatedTransition(item, transitions);
    return transition === null ? [] : [[transition, item] as const];
  }));
  const handles = handleItems.filter((item) => ![...restating.values()].includes(item)).map(handleChange);
  const work: StepChange[] = transitions.map((transition) => {
    const handle = restating.get(transition);
    const described = describeTransition(transition);
    return {
      name: workItemFacts(handle?.current ?? handle?.previous)?.goal ?? described.name,
      current: (handle === undefined ? null : phaseMove(handle)) ?? described.current,
      key: `work:${transition.work_item_id}:${transition.transition}`,
      kind: WORK_TRANSITION_KINDS[transition.transition] ?? "changed",
      typeLabel: null,
      previous: null,
      noise: false,
      source: { kind: "work", workItemId: transition.work_item_id, handle },
    };
  });
  const rows = [...variables, ...work, ...handles];
  return [...rows.filter((row) => !row.noise), ...rows.filter((row) => row.noise)];
}

const WAKE_CATEGORY_KEYS: Readonly<Record<string, TranslationKey>> = {
  im_dashboard: "workbench.stepDialog.wakeYourMessage",
  im: "workbench.stepDialog.wakeExternalMessage",
  other_context: "workbench.stepDialog.wakeOtherWork",
  event: "workbench.stepDialog.wakeEvent",
  system: "workbench.stepDialog.wakeSystem",
};

const STEP_REPORT_EVENT = "step.report";

const WAKE_ENTRY_KEYS: Readonly<Record<string, TranslationKey>> = {
  initial: "workbench.stepDialog.wakeTaskStart",
  continuation: "workbench.stepDialog.wakePreviousStep",
};

/** What woke a Step, or null where the recording does not say. */
export function stepWakeReason(trigger: DashboardStepWakeTriggerView | null | undefined): string | null {
  if (trigger === null || trigger === undefined) return null;
  // The Runtime's own report of a Step ending is what continues a Run, and it
  // arrives as a system input; to a reader that is the previous Step coming back.
  if (trigger.inputs?.some((input) => input.category === "system" && input.preview.includes(STEP_REPORT_EVENT))) {
    return t("workbench.stepDialog.wakeTemplate", { reason: t("workbench.stepDialog.wakePreviousStep") });
  }
  const first = trigger.categories?.[0];
  const key = first === undefined ? WAKE_ENTRY_KEYS[trigger.entry_state ?? ""] : WAKE_CATEGORY_KEYS[first];
  return key === undefined ? null : t("workbench.stepDialog.wakeTemplate", { reason: t(key) });
}

export type StepListFilter = "all" | "failed" | "waiting";

type StepListFacts = Pick<DashboardRunStepView, "status" | "tool_calls" | "unattributed_async_results" | "work_item_transitions">;

/**
 * A settled Step still waits while something it started has not answered, or
 * when it registered a wait, or when its Run rests after it. A Step's own
 * terminal says only how its code ended, which is why this reads those facts.
 */
export function stepIsWaiting(step: StepListFacts, restingRunTail: boolean): boolean {
  if (stepDotTone(step.status) !== "done") return false;
  return restingRunTail
    || (step.work_item_transitions ?? []).some((transition) => transition.transition === "wait_registered")
    || (step.unattributed_async_results ?? []).some((result) => result.outcome === null || result.outcome === undefined)
    || (step.tool_calls ?? []).some((call) => (call.async_results ?? []).some((result) => result.outcome === null || result.outcome === undefined));
}

export type StepListRow = Readonly<{
  stepId: string;
  number: number;
  label: string;
  searchText: string;
  tone: StatusTone;
  tokens: number;
}>;

/**
 * The step list's rows from the paged Step records. Everything a row shows
 * comes from those records, so a long Run's list reads no Step detail.
 */
export function stepListRows(
  steps: readonly DashboardRunStepView[],
  run: { phase: RunPhase; lastStepId: string | null } | null,
): readonly StepListRow[] {
  return steps.map((step) => {
    const number = stepNumber(step.step_seq);
    const label = step.agent_summary ?? t("personal.stepNumber", { number });
    const resting = run !== null && run.phase === "waiting" && run.lastStepId === step.step_id;
    return {
      stepId: step.step_id,
      number,
      label,
      searchText: step.agent_summary?.toLocaleLowerCase() ?? "",
      tone: stepIsWaiting(step, resting) ? "wait" : stepDotTone(step.status),
      tokens: (step.input_tokens ?? 0) + (step.output_tokens ?? 0),
    };
  });
}

/** Text search over the summary, or an exact Step number; then the status filter. */
export function filterStepRows(rows: readonly StepListRow[], query: string, filter: StepListFilter): readonly StepListRow[] {
  const needle = query.trim().toLocaleLowerCase();
  const asNumber = /^\d+$/.test(needle) ? Number(needle) : null;
  return rows.filter((row) => {
    if (filter === "failed" && row.tone !== "danger") return false;
    if (filter === "waiting" && row.tone !== "wait") return false;
    if (needle === "") return true;
    return row.number === asNumber || row.searchText.includes(needle);
  });
}
