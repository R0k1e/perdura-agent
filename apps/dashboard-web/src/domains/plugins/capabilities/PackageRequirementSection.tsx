import { Package } from "@phosphor-icons/react";
import { t } from "@/infra/i18n";
import {
  CapabilityFact,
  CapabilitySection,
  CapabilitySubsection,
  PLUGIN_PACKAGE_REQUIREMENT_SECTION_ID,
} from "./CapabilityShapes";
import type { PluginDetail } from "./pluginCapabilityModel";

// Requirements state what the package needs, never what it offers, so they are
// not a surface: they carry no PluginSurface member, they never reach the header
// fact line, and they sit after every surface section.
function requirementValue(version: string, optional: boolean): string {
  if (!optional) {
    return version;
  }
  return `${version} · ${t("plugins.detail.dependencyOptional")}`;
}

export function PackageRequirementSection({ detail }: { detail: PluginDetail }) {
  const pluginDependencies = detail.plugin_dependencies;
  const pythonDependencies = detail.python_dependencies;
  return (
    <CapabilitySection
      count={pluginDependencies.length + pythonDependencies.length}
      icon={<Package aria-hidden="true" size={16} />}
      id={PLUGIN_PACKAGE_REQUIREMENT_SECTION_ID}
      title={t("plugins.detail.requirements")}
    >
      {pluginDependencies.length === 0 ? null : (
        <CapabilitySubsection label={t("plugins.detail.sectionPluginDependencies")}>
          {pluginDependencies.map((dependency) => (
            <CapabilityFact
              key={dependency.name}
              name={<code>{dependency.name}</code>}
              value={<code>{requirementValue(dependency.version, dependency.optional)}</code>}
            />
          ))}
        </CapabilitySubsection>
      )}
      {pythonDependencies.length === 0 ? null : (
        <CapabilitySubsection label={t("plugins.detail.sectionPythonDependencies")}>
          {pythonDependencies.map((dependency) => (
            <CapabilityFact
              key={dependency.package}
              name={<code>{dependency.package}</code>}
              value={<code>{requirementValue(dependency.version, dependency.optional)}</code>}
            />
          ))}
        </CapabilitySubsection>
      )}
    </CapabilitySection>
  );
}
