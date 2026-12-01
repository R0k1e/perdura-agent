import { Grid, Text } from "@/primitives/StyleUtilities";
import { BookOpen } from "@phosphor-icons/react";
import { t } from "@/infra/i18n";
import { packageFileDirectory } from "../pluginPackageFileTree";
import {
  CapabilityRow,
  CapabilityRowList,
  SurfaceSection,
  SurfaceUnavailable,
} from "./CapabilityShapes";
import { PluginPackageFileTree } from "./PluginPackageFileTree";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";

export function SkillSurfaceSection({
  connectionId,
  detail,
  name,
  routeApi,
  version,
}: PluginSurfaceSectionProps) {
  const skills = detail.skills;
  return (
    <SurfaceSection
      count={skills.length === 0 ? null : skills.length}
      icon={<BookOpen aria-hidden="true" size={16} />}
      surface="skill"
    >
      {skills.length === 0 ? <SurfaceUnavailable surface="skill" /> : null}
      {skills.length === 0 ? null : (
        <CapabilityRowList>
          {skills.map((skill) => (
            <CapabilityRow
              body={
                <>
                  <Grid as="dl" columns="implicit" gap="normal" className="plugin-skill-facts">
                    {/* Rendered only when declared: a label with nothing after it
                        is what every builtin Skill produced before. */}
                    {skill.declaration.when_to_use === "" ? null : (
                      <div>
                        <dt>{t("plugins.detail.whenToUse")}</dt>
                        <dd>{skill.declaration.when_to_use}</dd>
                      </div>
                    )}
                    <div>
                      <dt>{t("plugins.detail.entrypoint")}</dt>
                      <dd>
                        <code>{skill.declaration.entrypoint}</code>
                      </dd>
                    </div>
                  </Grid>
                  <PluginPackageFileTree
                    connectionId={connectionId}
                    directory={packageFileDirectory(skill.declaration.entrypoint)}
                    files={skill.files}
                    name={name}
                    routeApi={routeApi}
                    version={version}
                  />
                </>
              }
              description={skill.declaration.description}
              key={skill.declaration.name}
              name={skill.declaration.name}
              trailing={
                <Text role="supporting" className="plugin-capability-note">
                  {t("plugins.detail.skillFileCount", { count: String(skill.files.length) })}
                </Text>
              }
            />
          ))}
        </CapabilityRowList>
      )}
    </SurfaceSection>
  );
}
