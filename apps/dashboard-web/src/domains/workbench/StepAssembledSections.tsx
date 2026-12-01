import { Text } from "@/primitives/StyleUtilities";
import type { AgentDataPlaneSection } from "@/generated/ui/schemas";
import type { ReactNode } from "react";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { MarkdownBlock } from "@/primitives/MarkdownBlock";
import { t } from "@/infra/i18n/t";
import { DataPlaneSection } from "./DataPlaneSection";
import { SectionCharacters } from "./DataPlaneObservationRegions";

/**
 * The recorded section kinds that already have a renderer, so this one draws
 * none of them: the live namespace is the observation section's
 * (`StepObservationSection`, the "functions"/"handles"/"variables" parts),
 * Code History is read as recorded entries and the Memory Index as its bundles,
 * each in its own right-column panel (`shell/panels`). What is left is the
 * prose — Task, Instructions, Pinned Context, and any kind a declared Data
 * Plane surface contributed, which is why this is stated as an exclusion
 * rather than a closed list: `AgentDataPlaneSectionKindValue` is open, and a
 * contributed section is prose the Agent was told exactly like the runtime's
 * own.
 *
 * "work" is not among them. No producer emits a work-kind section — Work
 * reaches the Agent through `TaskWorkItemHandle` alone — so the entry
 * excluded a section that never arrives, and a recorded snapshot that does
 * carry the retired name is prose like any other contributed kind
 * (DEAD-SECTION-KIND-001).
 */
const SECTION_KINDS_WITH_THEIR_OWN_RENDERER: ReadonlySet<string> = new Set([
  "functions",
  "handles",
  "variables",
  "code_history",
  "memory_index",
  "instance_memory_index",
]);

type CapabilityView = {
  readonly description: string;
  readonly kind: string;
  readonly members?: readonly {
    readonly kind: string;
    readonly name: string;
  }[];
  readonly name: string;
  readonly state?: string | null;
};

export function assembledProseSections(
  sections: readonly AgentDataPlaneSection[],
): readonly AgentDataPlaneSection[] {
  return sections.filter(
    (section) => !SECTION_KINDS_WITH_THEIR_OWN_RENDERER.has(section.kind),
  );
}

export function assembledProseCharacters(
  sections: readonly AgentDataPlaneSection[],
): number {
  return sections.reduce((sum, section) => sum + section.body.length, 0);
}

/**
 * What this Step was told, in the order it was told it.
 *
 * Full Context is the sole verbatim record of what the Provider received, and
 * Step Detail already owns that read; these sections are the same subject seen
 * as the structured recording it was assembled from. They are read per Step —
 * the assembly belongs to the Step whose detail this is, not to whichever Step
 * happens to be newest — which is what the retired scope context detail, bound
 * to the newest recorded Step, could not offer.
 *
 * Collapsed by default for the same reason the observation section is
 * (`a_step_detail_opens_showing_only_what_changed`): a reader who opened a
 * Step's detail came for what it changed, and each section states its own size
 * before it is opened.
 *
 * A missing structured recording is stated as missing. The verbatim Provider
 * prompt is never flattened back into these sections to stand in for it — the
 * two are separate recordings and only one of them is this.
 */
export function StepAssembledSections({
  capabilityInstruction,
  capabilities,
  sections,
  state,
  structuredUnavailable,
  summary,
}: {
  /** The resident Handle model recorded separately from capability facts. */
  capabilityInstruction: string | null;
  /** The exact structured system capability catalog recorded for this Step. */
  capabilities: readonly CapabilityView[] | null;
  /** The prose sections of this Step's recording, or null when none was kept. */
  sections: readonly AgentDataPlaneSection[] | null;
  state: ReactNode;
  structuredUnavailable: boolean;
  summary: string;
}) {
  return (
    <DisclosurePanel
      className="step-assembly"
      summary={
        <>
          <Text role="metadata" weight="regular" className="step-block-label">
            {t("workbench.stepDetailInspector.assemblyHeading")}
          </Text>
          <Text role="metadata" className="step-assembly-count">{summary}</Text>
        </>
      }
      summaryClassName="step-assembly-head"
    >
      {state}
      {structuredUnavailable ? (
        <Text as="p" role="supporting" className="step-empty">
          {t("workbench.stepDetailInspector.structuredAssemblyUnavailable")}
        </Text>
      ) : null}
      {capabilityInstruction !== null || (capabilities?.length ?? 0) > 0 ? (
        <DataPlaneSection
          defaultOpen={false}
          sectionIndex={null}
          selected={false}
          size={
            <SectionCharacters
              characters={
                (capabilityInstruction?.length ?? 0) +
                (capabilities
                  ?.map((item) => capabilityLine(item).length)
                  .reduce((sum, length) => sum + length, 0) ?? 0)
              }
            />
          }
          title={t("workbench.stepDetailInspector.capabilitiesHeading")}
        >
          {capabilityInstruction === null ? null : (
            <MarkdownBlock
              className="data-plane-markdown"
              sourceOnly
              text={capabilityInstruction}
            />
          )}
          {(capabilities?.length ?? 0) === 0 ? null : (
            <pre className="task-context-lines">
              {capabilities?.map(capabilityLine).join("\n")}
            </pre>
          )}
        </DataPlaneSection>
      ) : null}
      {(sections ?? []).map((section, index) => (
        <DataPlaneSection
          defaultOpen={false}
          key={`${section.kind}:${index}`}
          sectionIndex={null}
          selected={false}
          size={<SectionCharacters characters={section.body.length} />}
          title={section.title}
        >
          <MarkdownBlock className="data-plane-markdown" sourceOnly text={section.body} />
        </DataPlaneSection>
      ))}
    </DisclosurePanel>
  );
}

export function capabilityLine(capability: CapabilityView): string {
  const state =
    capability.state === null || capability.state === undefined
      ? ""
      : ` [${capability.state}]`;
  const heading = `${capability.kind} ${capability.name}${state}: ${capability.description}`;
  const members = (capability.members ?? [])
    .map((member) => `  ${member.kind} ${member.name}`)
    .join("\n");
  return members.length === 0 ? heading : `${heading}\n${members}`;
}
