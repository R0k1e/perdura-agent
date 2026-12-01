import { Text } from "@/primitives/StyleUtilities";
import { Note } from "@phosphor-icons/react";
import { t } from "@/infra/i18n";
import {
  CapabilityFact,
  CapabilityRow,
  CapabilityRowList,
  SurfaceSection,
  SurfaceUnavailable,
} from "./CapabilityShapes";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";

// `source_kind` and `root` reach the Dashboard as plain strings, because the
// section-kind vocabulary this surface contributes to is open and the projection
// states what was declared rather than what the host recognises. A value outside
// the vocabulary the host resolves is therefore printed as it was declared:
// blanking it would hide the one fact this page exists to show.
function sourceKindLabel(sourceKind: string): string {
  if (sourceKind === "paths") {
    return t("plugins.detail.dataPlaneSourcePaths");
  }
  if (sourceKind === "provider") {
    return t("plugins.detail.dataPlaneSourceProvider");
  }
  return sourceKind;
}

function pathRootLabel(root: string): string {
  if (root === "context_shared") {
    return t("plugins.detail.dataPlaneRootContextShared");
  }
  if (root === "run_workdir") {
    return t("plugins.detail.dataPlaneRootRunWorkdir");
  }
  return root;
}

/**
 * What this package puts in front of the Agent on every Step: one row per
 * declared contribution, naming the section kind it renders as, the title it
 * renders under, and whether the host reads files or invokes a callable to fill
 * it. A paths contribution opens onto the locations it reads; a provider one has
 * nothing to open, because its content exists only once the host asks for it.
 *
 * Two contributions may name one section kind, so a row is identified by its
 * position in the declared order rather than by that kind.
 */
export function DataPlaneSurfaceSection({ detail }: PluginSurfaceSectionProps) {
  const contributions = detail.data_plane.contributions;
  return (
    <SurfaceSection
      count={contributions.length === 0 ? null : contributions.length}
      icon={<Note aria-hidden="true" size={16} />}
      surface="data_plane"
    >
      {contributions.length === 0 ? <SurfaceUnavailable surface="data_plane" /> : null}
      {contributions.length === 0 ? null : (
        <CapabilityRowList>
          {contributions.map((contribution, index) => (
            <CapabilityRow
              body={
                contribution.paths.length === 0 ? undefined : (
                  <>
                    {contribution.paths.map((path) => (
                      <CapabilityFact
                        key={`${path.root}:${path.relative_path}`}
                        name={<code>{path.relative_path}</code>}
                        value={pathRootLabel(path.root)}
                      />
                    ))}
                  </>
                )
              }
              description={contribution.title}
              key={`${contribution.section_kind}:${index}`}
              name={contribution.section_kind}
              trailing={
                <Text role="supporting" className="plugin-capability-note">
                  {sourceKindLabel(contribution.source_kind)}
                </Text>
              }
            />
          ))}
        </CapabilityRowList>
      )}
    </SurfaceSection>
  );
}
