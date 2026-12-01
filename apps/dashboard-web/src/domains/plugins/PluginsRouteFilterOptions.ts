import {
  PluginSurface,
} from "@/generated/ui/schemas";
import type {
  PluginArtifactLocation,
  PluginBindingsViewOutput,
  DashboardPluginCatalogFamilyViewOutput,
} from "@/generated/ui/schemas";
import { localizedText, t } from "@/infra/i18n";
import type { TranslationKey } from "@/infra/i18n";
import { pluginSurfaceNameKey } from "@/infra/i18n/domains/plugins";
import {
  resolvePluginBinding,
} from "./pluginDetailModel";

/**
 * The one surface order in the frontend, read straight off the generated enum.
 * PluginSurface declares its members in reading order, so the detail header
 * fact line and the detail body outline present the same surfaces in the same
 * sequence without either of them holding a second list.
 */
export const PLUGIN_SURFACE_ORDER: readonly PluginSurface[] = PluginSurface.options;

/**
 * What a reader calls a plugin, in the order the catalog list groups them. A
 * type groups declared surfaces; it is a reading of the declaration, never a
 * second declaration.
 */
export const PLUGIN_TYPES = [
  "tools",
  "model_services",
  "im",
  "skills",
  "interface",
  "other",
] as const;

export type PluginType = (typeof PLUGIN_TYPES)[number];

/**
 * Every surface reads as exactly one type. Indexing by the full enum makes a
 * new surface a type error here rather than a plugin no type filter can find.
 */
const PLUGIN_TYPE_BY_SURFACE = {
  tool: "tools",
  skill: "skills",
  memory: "other",
  data_plane: "other",
  message_guide: "other",
  hook: "other",
  provider: "model_services",
  im: "im",
  ui: "interface",
  port: "other",
  config: "other",
  filesystem_plane: "other",
} as const satisfies Record<PluginSurface, PluginType>;

/**
 * The one group a plugin is listed under when it declares several types: the
 * one that says most about what it is for. A messaging plugin that also exposes
 * tools is an IM plugin; a provider that also needs configuration is a model
 * service. A package that declares no surface reads as Other.
 */
const PRIMARY_TYPE_PRECEDENCE: readonly PluginType[] = [
  "model_services",
  "im",
  "interface",
  "skills",
  "tools",
  "other",
];

const PLUGIN_TYPE_KEYS = {
  tools: "plugins.filters.typeTools",
  skills: "plugins.filters.typeSkills",
  model_services: "plugins.filters.typeModelServices",
  im: "plugins.filters.typeIm",
  interface: "plugins.filters.typeInterface",
  other: "plugins.filters.typeOther",
} as const satisfies Record<PluginType, TranslationKey>;

export function pluginSurfaceType(surface: PluginSurface): PluginType {
  return PLUGIN_TYPE_BY_SURFACE[surface];
}

export function pluginPrimaryType(surfaces: readonly PluginSurface[]): PluginType {
  const types = new Set(surfaces.map(pluginSurfaceType));
  return PRIMARY_TYPE_PRECEDENCE.find((type) => types.has(type)) ?? "other";
}

export type PluginCatalogGroup = Readonly<{
  families: readonly DashboardPluginCatalogFamilyViewOutput[];
  type: PluginType;
}>;

/**
 * The catalog list's groups: every family under the primary type of its latest
 * version, in `PLUGIN_TYPES` order, keeping the families' own order inside a
 * group. A type no family reads as has no group.
 */
export function groupPluginFamiliesByType(
  families: readonly DashboardPluginCatalogFamilyViewOutput[],
): readonly PluginCatalogGroup[] {
  const byType = new Map<PluginType, DashboardPluginCatalogFamilyViewOutput[]>();
  for (const family of families) {
    const latest = family.versions.find((version) => version.version === family.latest_version);
    if (latest === undefined) {
      throw new Error(
        `groupPluginFamiliesByType family=${family.name} latest_version=${family.latest_version} is absent from versions`,
      );
    }
    const type = pluginPrimaryType(latest.surfaces);
    byType.set(type, [...(byType.get(type) ?? []), family]);
  }
  return PLUGIN_TYPES.flatMap((type) => {
    const members = byType.get(type);
    return members === undefined ? [] : [{ families: members, type }];
  });
}

export function pluginTypeLabel(type: PluginType): string {
  return t(PLUGIN_TYPE_KEYS[type]);
}

/**
 * The Instance state of one package, read only from its Instance binding. A
 * failed load outranks missing configuration: a package that did not load
 * cannot be configured into working.
 */
export type PluginInstanceStatus =
  | "refused"
  | "enabled"
  | "configuration_required"
  | "load_failed"
  | "disabled";

export function pluginInstanceStatus(
  family: DashboardPluginCatalogFamilyViewOutput,
  bindings: PluginBindingsViewOutput,
): PluginInstanceStatus {
  // A stored package this build rejects cannot be enabled; only its removal is left.
  if (family.versions.some((version) => version.refusal != null)) {
    return "refused";
  }
  const binding = resolvePluginBinding(bindings, family.name);
  if (binding === null) {
    return "disabled";
  }
  if (binding.load_state === "failed") {
    return "load_failed";
  }
  return binding.config_state === "required" ? "configuration_required" : "enabled";
}

/**
 * Every status a reader can select. An enabled package is the settled case, so
 * it has no filter of its own: it is everything the other two leave out. A
 * package needs attention only while it is bound at the Instance.
 */
export const PLUGIN_STATUS_FILTERS = [
  "all",
  "needs_attention",
  "disabled",
] as const;

export type PluginStatusFilter = (typeof PLUGIN_STATUS_FILTERS)[number];

export type PluginCatalogFilters = Readonly<{
  status: PluginStatusFilter;
}>;

export type PluginCatalogFilterOption = Readonly<{
  count: number;
  id: PluginStatusFilter;
  label: string;
}>;

export type PluginCatalogFilterOptions = Readonly<{
  statuses: readonly PluginCatalogFilterOption[];
}>;

export const DEFAULT_PLUGIN_CATALOG_FILTERS: PluginCatalogFilters = Object.freeze({
  status: "all",
});

const STATUS_FILTER_KEYS = {
  all: "plugins.filters.all",
  needs_attention: "plugins.filters.needsAttention",
  disabled: "plugins.filters.disabled",
} as const satisfies Record<PluginStatusFilter, TranslationKey>;

const ARTIFACT_LOCATION_KEYS = {
  builtin: "plugins.filters.artifactLocationBuiltin",
  catalog: "plugins.filters.artifactLocationCatalog",
} as const satisfies Record<PluginArtifactLocation, TranslationKey>;

export function pluginSurfaceLabel(surface: PluginSurface): string {
  return t(pluginSurfaceNameKey(surface));
}

export function pluginArtifactLocationLabel(
  artifactLocation: PluginArtifactLocation,
): string {
  return t(ARTIFACT_LOCATION_KEYS[artifactLocation]);
}

function matchesStatus(status: PluginInstanceStatus, filter: PluginStatusFilter): boolean {
  switch (filter) {
    case "all": return true;
    case "needs_attention": return status === "configuration_required" || status === "load_failed" || status === "refused";
    case "disabled": return status === "disabled";
  }
}

export function pluginMatchesCatalogFilters(
  family: DashboardPluginCatalogFamilyViewOutput,
  bindings: PluginBindingsViewOutput,
  filters: PluginCatalogFilters,
  searchQuery: string,
): boolean {
  if (!matchesStatus(pluginInstanceStatus(family, bindings), filters.status)) {
    return false;
  }
  const query = searchQuery.trim().toLocaleLowerCase();
  if (query === "") {
    return true;
  }
  return [
    family.name,
    ...family.versions.flatMap((version) => [
      version.description,
      localizedText(version.display_description),
      ...version.surfaces,
    ]),
  ].some((value) => value.toLocaleLowerCase().includes(query));
}

export function buildPluginCatalogFilterOptions(
  packages: readonly DashboardPluginCatalogFamilyViewOutput[],
  bindings: PluginBindingsViewOutput,
): PluginCatalogFilterOptions {
  const statuses = packages.map((family) => pluginInstanceStatus(family, bindings));
  return {
    statuses: PLUGIN_STATUS_FILTERS.map((filter) => ({
      count: statuses.filter((status) => matchesStatus(status, filter)).length,
      id: filter,
      label: t(STATUS_FILTER_KEYS[filter]),
    })),
  };
}
