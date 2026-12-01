import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import type {
  AgentDataPlaneFunctionOutput,
  AgentDataPlaneSection,
  AgentDataPlaneVariableOutput,
  DashboardVariableMemoryViewOutput,
} from "@/generated/ui/schemas";
import { LeafCard } from "@/primitives/LeafCard";
import { SectionEmptyNote } from "@/primitives/SectionEmptyNote";
import { t } from "@/infra/i18n/t";
import {
  FunctionEntryHead,
  FunctionEntryProvenance,
  VariableEntryHead,
  VariableMemoryNote,
} from "./DataPlaneEntry";

/**
 * The Functions and Variables regions of a recorded namespace observation —
 * what a Task's live objects are, at whichever Step recorded them.
 *
 * Shared verbatim between the Step inspector's collapsed observation section
 * (one recorded Step's snapshot) and the "what does this Task hold now"
 * context detail (the newest recorded snapshot): both read the same
 * `DashboardStepFullContextView` projection through the same rendering, and
 * differ only in which Step's snapshot they were handed.
 */

/** What one section costs the prompt, at the end of its own head. */
export function SectionCharacters({ characters }: { characters: number | null }) {
  if (characters === null) {
    return null;
  }
  return <>{t("workbench.dataPlane.charactersTemplate", { count: characters })}</>;
}

/** How many characters the recorded assembly spent on one section kind. */
export function sectionCharacters(
  sections: readonly AgentDataPlaneSection[],
  kind: string,
): number | null {
  const matching = sections.filter((section) => section.kind === kind);
  if (matching.length === 0) {
    return null;
  }
  return matching.reduce((sum, section) => sum + section.body.length, 0);
}

export function FunctionRegion({
  dataPlaneSectionIndex,
  functions,
  onOpenStep,
  selected,
  stepIndexOf,
}: {
  dataPlaneSectionIndex: number | null;
  functions: readonly AgentDataPlaneFunctionOutput[];
  onOpenStep: (stepId: string) => void;
  selected: boolean;
  stepIndexOf: (stepId: string) => number | undefined;
}) {
  if (dataPlaneSectionIndex === null && functions.length === 0) {
    return <SectionEmptyNote statement={t("shell.panelColumn.functionsEmpty")} />;
  }
  return (
    <Grid as="section" columns="implicit" gap="tight"
      className="data-plane-region"
      data-data-plane-section-index={dataPlaneSectionIndex ?? undefined}
      data-selected={selected ? "true" : undefined}
    >
      <Grid columns="single" gap="0" className="data-plane-entry-list">
        {functions.map((entry) => (
          <div className="data-plane-entry" key={entry.public_path}>
            <Row gap="tight" className="data-plane-entry-head">
              <FunctionEntryHead fn={entry} />
              <FunctionEntryProvenance
                fn={entry}
                onOpenStep={onOpenStep}
                stepIndexOf={stepIndexOf}
              />
            </Row>
            {entry.documentation_summary === "" ? null : (
              <Text as="p" role="supporting" className="data-plane-entry-doc">{entry.documentation_summary}</Text>
            )}
          </div>
        ))}
      </Grid>
    </Grid>
  );
}

const SCALAR_VARIABLE_TYPES = new Set([
  "bool",
  "bytes",
  "float",
  "int",
  "NoneType",
  "Path",
  "PosixPath",
  "str",
]);

function variableRailPreview(variable: AgentDataPlaneVariableOutput) {
  if (
    !SCALAR_VARIABLE_TYPES.has(variable.value_type) ||
    variable.bounded_value_excerpt.length > 120
  ) {
    return null;
  }
  return <Text as="code" role="metadata" className="data-plane-variable-preview">{variable.bounded_value_excerpt}</Text>;
}

export function VariableRegion({
  dataPlaneSectionIndex,
  hasVariables,
  memory,
  onOpenVariable,
  selectedPath,
  selected,
  visibleVariables,
}: {
  dataPlaneSectionIndex: number | null;
  // Whether the recorded snapshot holds any Variable at all, unfiltered — the
  // guard against an empty region. `visibleVariables` alone cannot answer
  // this: a filter with nothing matching it is not the same state as a Task
  // holding no Variables.
  hasVariables: boolean;
  memory: DashboardVariableMemoryViewOutput | null;
  onOpenVariable: (publicPath: string) => void;
  selectedPath: string | null;
  selected: boolean;
  visibleVariables: readonly AgentDataPlaneVariableOutput[];
}) {
  if (dataPlaneSectionIndex === null && !hasVariables) {
    return <SectionEmptyNote statement={t("shell.panelColumn.valuesEmpty")} />;
  }
  return (
    <Grid as="section" columns="implicit" gap="tight"
      className="data-plane-region data-plane-variable-region"
      data-data-plane-section-index={dataPlaneSectionIndex ?? undefined}
      data-selected={selected ? "true" : undefined}
    >
      {/* What the sandbox measured, against the limit it holds it under. The
          sandbox is the only side that can measure a live Python object, so
          nothing here is re-derived at read time. */}
      <VariableMemoryNote memory={memory} />
      <Grid columns="single" gap="0" className="data-plane-entry-list">
        {visibleVariables.map((variable) => (
          <LeafCard
            as="button"
            className="data-plane-entry data-plane-variable-row"
            contentClassName="data-plane-variable-row-content"
            key={variable.public_path}
            onClick={() => onOpenVariable(variable.public_path)}
            selected={selectedPath === variable.public_path}
            title={variable.public_path}
          >
            <Row gap="tight" className="data-plane-entry-head">
              <VariableEntryHead
                memory={memory}
                variable={variable}
              />
            </Row>
            {variableRailPreview(variable)}
          </LeafCard>
        ))}
      </Grid>
    </Grid>
  );
}
