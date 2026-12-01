import { Text } from "@/primitives/StyleUtilities";
import { useMemo } from "react";
import type { DashboardStepFullContextView } from "@/generated/ui/schemas";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { Term } from "@/primitives/Term";
import { t } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n";
import { toHandleViewModels } from "./recordedStepModels";
import { HandleRail } from "./HandleRail";
import { DataPlaneSection } from "./DataPlaneSection";
import {
  FunctionRegion,
  SectionCharacters,
  sectionCharacters,
  VariableRegion,
} from "./DataPlaneObservationRegions";
import type { SnapshotRead } from "./HandleRail";

// A Step this observation was recorded against is already the page a reader
// is on, so a Function's own provenance jump (which Step created/modified it,
// possibly a different one) is not offered from inside this collapsed
// section — following it means leaving the Step whose detail this is.
function noStepIndexOf(): undefined {
  return undefined;
}

const READ_IS_CURRENT: SnapshotRead = { error: null, loading: false, observedAt: null };

/**
 * One clause per `FullStateReason` member (PROMPT-TAIL-011), keyed by the
 * recorded reason's own wire spelling -- a reason added to the contract
 * without an entry here reads as the contract change it is rather than
 * falling back to another reason's copy.
 */
const STATE_FORM_FULL_REASON_KEYS: Readonly<Record<string, TranslationKey>> = {
  no_anchor: "workbench.stepDetailInspector.stateFormFullReasonNoAnchorLabel",
  interrupted_namespace:
    "workbench.stepDetailInspector.stateFormFullReasonInterruptedNamespaceLabel",
  agent_refresh: "workbench.stepDetailInspector.stateFormFullReasonAgentRefreshLabel",
  changes_not_shorter:
    "workbench.stepDetailInspector.stateFormFullReasonChangesNotShorterLabel",
};

/**
 * Whether this Step's recorded state segment was a full statement or a
 * changes form, read straight from the recorded snapshot's
 * `state_form`/`state_full_reason` (PROMPT-TAIL-011, APPEND-011) -- never by
 * parsing the `[State @ Step N]` / `[State Changes @ Step N]` heading text,
 * which this surface never even receives as its own field. A changes form is
 * always relative to the Step immediately before it, so it names no base
 * Step of its own (`CurrentState`'s former anchor-Step field is gone).
 * `null` for a Step whose recorded snapshot carries no state segment at all
 * (a snapshot that predates the split, or one whose state carried no
 * sections).
 */
export function stateFormLabel(context: DashboardStepFullContextView | null): string | null {
  const form = context?.state_form ?? null;
  if (form === null || form === undefined) {
    return null;
  }
  if (form === "changes") {
    return t("workbench.stepDetailInspector.stateFormChangesLabel");
  }
  const reason = context?.state_full_reason ?? null;
  const reasonText = t(
    reason === null || reason === undefined
      ? "workbench.stepDetailInspector.stateFormFullReasonUnknownLabel"
      : (STATE_FORM_FULL_REASON_KEYS[reason] ??
          "workbench.stepDetailInspector.stateFormFullReasonUnknownLabel"),
  );
  return t("workbench.stepDetailInspector.stateFormFullTemplate", { reason: reasonText });
}

/**
 * The observation a recorded Step's snapshot carries: what it defined
 * (Functions), what it was holding (Variables), and what it had open
 * (Handles) — the same three live sections `domains/workbench/viewModels.ts`'s
 * `toHandleViewModels` and `DataPlaneObservationRegions` already render for
 * "what does this Task hold now"; only the entry point differs; the content
 * is the same recorded projection at whichever Step this is.
 *
 * Collapsed by default (`a_step_detail_opens_showing_only_what_changed`): a
 * reader who opened a Step's detail came for what it changed, and this is
 * additional context a heading states the size of without forcing it open.
 */
export function StepObservationSection({
  context,
  onOpenHandle,
  onOpenVariable,
}: {
  context: DashboardStepFullContextView | null;
  onOpenHandle: (publicPath: string) => void;
  onOpenVariable: (publicPath: string) => void;
}) {
  const sections = context?.data_plane_sections ?? [];
  const functions = context?.live_functions ?? [];
  const variables = context?.live_variables ?? [];
  const handles = useMemo(() => toHandleViewModels(context), [context]);
  const stateForm = stateFormLabel(context);

  return (
    <DisclosurePanel
      className="step-observation"
      summary={
        <>
          <Text role="metadata" weight="regular" className="step-block-label">
            {t("workbench.stepDetailInspector.observationHeading")}
          </Text>
          <Text role="metadata" className="step-observation-count">
            {t("workbench.stepDetailInspector.observationCountTemplate", {
              functions: functions.length,
              variables: variables.length,
              handles: handles.length,
            })}
          </Text>
          {stateForm === null ? null : (
            <Text role="metadata" className="step-observation-state-form">{stateForm}</Text>
          )}
        </>
      }
      summaryClassName="step-observation-head"
    >
      {/* Function, Value and Handle are what a Step observed. This section renders
          only behind a Step's Run details, which is the one place that can afford
          those three words; each `title` shares its line with a count and a size. */}
      <DataPlaneSection
        count={t("workbench.dataPlane.functionsCountTemplate", { count: functions.length })}
        sectionIndex={null}
        selected={false}
        size={<SectionCharacters characters={sectionCharacters(sections, "functions")} />}
        title={<Term term="function" />}
      >
        <FunctionRegion
          dataPlaneSectionIndex={null}
          functions={functions}
          onOpenStep={() => undefined}
          selected={false}
          stepIndexOf={noStepIndexOf}
        />
      </DataPlaneSection>
      <DataPlaneSection
        count={t("workbench.dataPlane.variablesCountTemplate", { count: variables.length })}
        sectionIndex={null}
        selected={false}
        size={<SectionCharacters characters={sectionCharacters(sections, "variables")} />}
        title={<Term term="value" />}
      >
        <VariableRegion
          dataPlaneSectionIndex={null}
          hasVariables={variables.length > 0}
          memory={context?.variable_memory ?? null}
          onOpenVariable={onOpenVariable}
          selected={false}
          selectedPath={null}
          visibleVariables={variables}
        />
      </DataPlaneSection>
      <DataPlaneSection
        count={t("workbench.dataPlane.handlesCountTemplate", { count: handles.length })}
        sectionIndex={null}
        selected={false}
        size={<SectionCharacters characters={sectionCharacters(sections, "handles")} />}
        title={<Term term="handle" />}
      >
        <HandleRail
          handles={handles}
          onOpenHandle={onOpenHandle}
          read={READ_IS_CURRENT}
          selectedPath={null}
        />
      </DataPlaneSection>
    </DisclosurePanel>
  );
}
