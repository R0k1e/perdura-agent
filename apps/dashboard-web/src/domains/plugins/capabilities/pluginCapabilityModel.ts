import type {
  DashboardPluginDetailViewOutput,
  DashboardPluginPortViewOutput,
  PluginSurface,
} from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { PLUGIN_SURFACE_ORDER } from "../PluginsRouteFilterOptions";

export type PluginDetail = DashboardPluginDetailViewOutput;

/** Whether a fact the page had to fetch is here yet, and what it turned out to be. */
export type AsyncFactStatus = "loading" | "error" | "ready";

/**
 * The configuration region already owns this package's declared fields and, for a
 * IM package, its profiles. The Capabilities region reads the same query so
 * the config and IM sections state what that region holds without becoming a
 * second editor or a second request.
 */
export type PluginDeclaredConfigField = Readonly<{
  name: string;
  requirement: "required" | "optional" | "declared";
}>;

export type PluginDeclaredConfiguration = Readonly<{
  fields: readonly PluginDeclaredConfigField[];
  imProfileCount: number;
  status: AsyncFactStatus;
}>;

export type PluginDeclaredPorts = Readonly<{
  ports: readonly DashboardPluginPortViewOutput[];
  status: AsyncFactStatus;
}>;

/**
 * The surfaces the configuration region renders, and the only place that split
 * is written down. Both of these declare configuration the region already reads
 * and writes: a config package declares the fields of the form, an IM
 * package declares the profiles inside it. The Capabilities region used to list
 * their names a second time beside a link back, which made the same declaration
 * answer to two places and told the reader nothing the form did not.
 *
 * A surface absent from here is rendered by Capabilities, and `CapabilitySurface`
 * makes that exhaustive: adding a PluginSurface without listing it here fails to
 * type until Capabilities grows a section for it.
 */
const CONFIGURATION_SURFACES = ["config", "im"] as const;

export type ConfigurationSurface = (typeof CONFIGURATION_SURFACES)[number];

export type CapabilitySurface = Exclude<PluginSurface, ConfigurationSurface>;

export function isConfigurationSurface(
  surface: PluginSurface,
): surface is ConfigurationSurface {
  return (CONFIGURATION_SURFACES as readonly PluginSurface[]).includes(surface);
}

export type PluginSurfaceSectionProps = Readonly<{
  configuration: PluginDeclaredConfiguration;
  connectionId: string;
  detail: PluginDetail;
  name: string;
  ports: PluginDeclaredPorts;
  routeApi: ApiClient;
  version: string;
}>;

/**
 * How many rows each surface section has to show. Presence and the rendered
 * count are the same number, read from this one table, so a section can never
 * advertise a count it does not fill or appear with nothing in it.
 *
 * A mounted dashboard descriptor is deliberately absent: it decides the ui
 * section's preview state, never whether that section exists, because a declared
 * UI is a declaration whether or not this scope currently mounts it.
 */
const SURFACE_CONTENT_COUNT: Readonly<
  Record<PluginSurface, (props: PluginSurfaceSectionProps) => number>
> = {
  tool: ({ detail }) => detail.tools.length + detail.handles.length,
  skill: ({ detail }) => detail.skills.length,
  memory: ({ detail }) =>
    detail.memory === null || detail.memory === undefined ? 0 : 1,
  data_plane: ({ detail }) => detail.data_plane.contributions.length,
  message_guide: ({ detail }) =>
    detail.message_guides.length + detail.message_definitions.length,
  hook: ({ detail }) => detail.hooks.length,
  provider: ({ detail }) => detail.providers.length,
  im: ({ configuration }) => configuration.imProfileCount,
  ui: ({ detail }) => (detail.ui === null || detail.ui === undefined ? 0 : 1),
  port: ({ ports }) => ports.ports.length,
  config: ({ configuration }) => configuration.fields.length,
  filesystem_plane: ({ detail }) => detail.filesystem.length,
};

function pluginSurfaceContentCount(
  surface: PluginSurface,
  props: PluginSurfaceSectionProps,
): number {
  return SURFACE_CONTENT_COUNT[surface](props);
}

/**
 * The surfaces this exact package declares, in PluginSurface order.
 *
 * A surface counts as declared when the backend's own surface tuple names it, or
 * when the detail response carries content for it. The two agree for a loaded
 * package; the union is what makes "every surface in the header fact line has a
 * section to jump to" true by construction rather than by coincidence.
 */
export function pluginDeclaredSurfaces(
  surfaces: readonly PluginSurface[],
  props: PluginSurfaceSectionProps,
): readonly PluginSurface[] {
  return PLUGIN_SURFACE_ORDER.filter(
    (surface) =>
      surfaces.includes(surface) || pluginSurfaceContentCount(surface, props) > 0,
  );
}

/** Whether the whole region has anything at all to say about this package. */
export function pluginHasPackageRequirements(detail: PluginDetail): boolean {
  return detail.plugin_dependencies.length > 0 || detail.python_dependencies.length > 0;
}
