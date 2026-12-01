import { Grid } from "@/primitives/StyleUtilities";
import { FolderOpen } from "@phosphor-icons/react";
import { t } from "@/infra/i18n";
import type { ArtifactCopyScopeOutput } from "@/generated/ui/schemas";
import { packageDirectoryPrefix } from "../pluginPackageFileTree";
import {
  CapabilityFact,
  SurfaceSection,
  SurfaceUnavailable,
} from "./CapabilityShapes";
import { PluginPackageFileTree } from "./PluginPackageFileTree";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";

const COPY_SCOPE_LABEL_KEYS: Readonly<
  Record<
    ArtifactCopyScopeOutput,
    "plugins.detail.artifactScopePerContext" | "plugins.detail.artifactScopePerRun"
  >
> = {
  context: "plugins.detail.artifactScopePerContext",
  run: "plugins.detail.artifactScopePerRun",
};

// The injected files themselves, listed from the same canonical package
// membership a Skill lists from and read through the same asset endpoint.
export function FilesystemPlaneSurfaceSection({
  connectionId,
  detail,
  name,
  routeApi,
  version,
}: PluginSurfaceSectionProps) {
  const planes = detail.filesystem;
  return (
    <SurfaceSection
      count={planes.length === 0 ? null : planes.length}
      icon={<FolderOpen aria-hidden="true" size={16} />}
      surface="filesystem_plane"
    >
      {planes.length === 0 ? <SurfaceUnavailable surface="filesystem_plane" /> : null}
      {planes.map((plane) => (
        <Grid columns="single" gap="normal" key={plane.declaration.package_relative_source}>
          <CapabilityFact
            name={
              <code>
                {t("plugins.detail.filesystemSourceToTarget", {
                  source: plane.declaration.package_relative_source,
                  target: plane.declaration.plugin_relative_target,
                })}
              </code>
            }
            value={t(COPY_SCOPE_LABEL_KEYS[plane.declaration.scope])}
          />
          {plane.files.length === 0 ? null : (
            <PluginPackageFileTree
              connectionId={connectionId}
              directory={packageDirectoryPrefix(plane.declaration.package_relative_source)}
              files={plane.files}
              name={name}
              routeApi={routeApi}
              version={version}
            />
          )}
        </Grid>
      ))}
    </SurfaceSection>
  );
}
