import { Cluster, Grid, Inline, Text } from "@/primitives/StyleUtilities";
import { Lock } from "@phosphor-icons/react";
import type { ReactElement } from "react";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SectionEmptyNote } from "@/primitives/SectionEmptyNote";
import { t } from "@/infra/i18n";
import { FailureNote } from "@/infra/platform/failurePresentation";
import type { ApiClient } from "@/infra/platform/apiClient";
import type { PluginSurface } from "@/generated/ui/schemas";
import { PluginDetailSection } from "./PluginDetailSection";
import { PluginMcpAuthorizationCard } from "./PluginMcpAuthorizationCard";
import {
  usePluginConfigurationQuery,
  usePluginDetailQuery,
  usePluginPortsQuery,
} from "./pluginRouteQueries";
import type { PluginConfigViewOutput } from "./pluginRouteQueries";
import { DataPlaneSurfaceSection } from "./capabilities/DataPlaneSurfaceSection";
import { FilesystemPlaneSurfaceSection } from "./capabilities/FilesystemPlaneSurfaceSection";
import { HookSurfaceSection } from "./capabilities/HookSurfaceSection";
import { MemorySurfaceSection } from "./capabilities/MemorySurfaceSection";
import { MessageGuideSurfaceSection } from "./capabilities/MessageGuideSurfaceSection";
import { PackageRequirementSection } from "./capabilities/PackageRequirementSection";
import { PortSurfaceSection } from "./capabilities/PortSurfaceSection";
import { ProviderSurfaceSection } from "./capabilities/ProviderSurfaceSection";
import { SkillSurfaceSection } from "./capabilities/SkillSurfaceSection";
import { ToolSurfaceSection } from "./capabilities/ToolSurfaceSection";
import { UiSurfaceSection } from "./capabilities/UiSurfaceSection";
import {
  isConfigurationSurface,
  pluginDeclaredSurfaces,
  pluginHasPackageRequirements,
  type AsyncFactStatus,
  type CapabilitySurface,
  type PluginDeclaredConfigField,
  type PluginDeclaredConfiguration,
  type PluginDeclaredPorts,
  type PluginSurfaceSectionProps,
} from "./capabilities/pluginCapabilityModel";

// Configuration owns its fields; port controls remain visible while the other
// declared surfaces share one secondary technical inventory.
type TechnicalSurface = Exclude<CapabilitySurface, "port">;

const SURFACE_SECTIONS: Readonly<
  Record<TechnicalSurface, (props: PluginSurfaceSectionProps) => ReactElement>
> = {
  tool: ToolSurfaceSection,
  skill: SkillSurfaceSection,
  memory: MemorySurfaceSection,
  data_plane: DataPlaneSurfaceSection,
  message_guide: MessageGuideSurfaceSection,
  hook: HookSurfaceSection,
  provider: ProviderSurfaceSection,
  ui: UiSurfaceSection,
  filesystem_plane: FilesystemPlaneSurfaceSection,
};

function asyncFactStatus(isLoading: boolean, isError: boolean): AsyncFactStatus {
  if (isLoading) {
    return "loading";
  }
  if (isError) {
    return "error";
  }
  return "ready";
}

/**
 * The field names one package declares, split by requiredness. Every scope
 * answers with the same view, so there is one reading of this and no scope from
 * which the split is unavailable.
 */
function declaredConfigFields(
  view: PluginConfigViewOutput | undefined,
): readonly PluginDeclaredConfigField[] {
  if (view === undefined) {
    return [];
  }
  return [
    ...view.required.map((field) => ({ name: field.name, requirement: "required" as const })),
    ...view.optional.map((field) => ({ name: field.name, requirement: "optional" as const })),
  ];
}

function declaredIMProfileCount(view: PluginConfigViewOutput | undefined): number {
  if (view === undefined || view.editor_kind !== "im") {
    return 0;
  }
  return view.values.profiles.length;
}

export function PluginCapabilitiesSection({
  connectionId,
  name,
  routeApi,
  surfaces,
  version,
}: {
  connectionId: string;
  name: string;
  routeApi: ApiClient;
  surfaces: readonly PluginSurface[];
  version: string;
}) {
  const detailQuery = usePluginDetailQuery(connectionId, name, version, routeApi);
  // A package that declares no port or UI surface asks the backend for neither.
  const portsQuery = usePluginPortsQuery(
    connectionId,
    name,
    surfaces.includes("port"),
    routeApi,
  );
  const configurationQuery = usePluginConfigurationQuery(
    connectionId,
    name,
    version,
    routeApi,
  );
  const detail = detailQuery.data;

  const ports: PluginDeclaredPorts = {
    ports: portsQuery.data?.ports ?? [],
    status: asyncFactStatus(portsQuery.isLoading, portsQuery.isError),
  };
  const configuration: PluginDeclaredConfiguration = {
    fields: declaredConfigFields(configurationQuery.data),
    imProfileCount: declaredIMProfileCount(configurationQuery.data),
    status: asyncFactStatus(
      configurationQuery.isLoading,
      configurationQuery.error !== null,
    ),
  };

  return (
    <>
      <PluginDetailSection
        action={
          <Inline as="span" align="center" gap="tight" className="perdura-text-supporting plugin-detail-section-note">
            <Lock aria-hidden="true" size={13} />
            {t("plugins.detail.capabilitiesReadonly", { version })}
          </Inline>
        }
        className="plugin-capabilities"
        headingId="plugin-capabilities-heading"
        title={t("plugins.detail.capabilities")}
      >
        {detailQuery.isLoading ? (
          <div className="plugin-capabilities-loading">
            <LoadingIndicator label={t("plugins.detail.detailLoading")} layout="block" />
          </div>
        ) : null}
        {!detailQuery.isLoading && (detailQuery.isError || detail === undefined) ? (
          <Cluster wrap="nowrap" justify="space-between" className="plugin-capabilities-error">
            {/*
              This branch is reachable in two states: the query rejected, and
              the query has not produced detail without rejecting — a paused
              request, which is what an offline reader gets. Only the first
              carries a value to state. `FailureNote` renders nothing at all
              for an absent failure, context line included, so the second state
              gave the reader a retry control beside no text; the region states
              its own sentence there, which is what `failure` already admits.
            */}
            <FailureNote
              context={t("plugins.detail.detailError")}
              failure={detailQuery.error ?? t("plugins.detail.detailUnavailable")}
            />
            <Button onClick={() => void detailQuery.refetch()} size="sm" variant="secondary">
              {t("plugins.catalog.retry")}
            </Button>
          </Cluster>
        ) : null}
        {!detailQuery.isLoading && !detailQuery.isError && detail !== undefined ? (
          <>
            {detail.warnings.map((warning) => (
              <Text key={warning} role="supporting" className="plugin-warning">
                {warning}
              </Text>
            ))}
            {surfaces.includes("port") || ports.ports.length > 0 ? (
              <PortSurfaceSection
                configuration={configuration}
                connectionId={connectionId}
                detail={detail}
                name={name}
                ports={ports}
                routeApi={routeApi}
                version={version}
              />
            ) : null}
            <DisclosurePanel className="plugin-technical-details" summary={t("plugins.detail.technicalDetails")}>
              <PluginCapabilityOutline
                props={{
                  configuration,
                  connectionId,
                  detail,
                  name,
                  ports,
                  routeApi,
                  version,
                }}
                surfaces={surfaces}
              />
            </DisclosurePanel>
          </>
        ) : null}
      </PluginDetailSection>
      {detail?.mcp_servers.map((server) => (
        <PluginMcpAuthorizationCard
          key={server.connect_id}
          routeApi={routeApi}
          server={server}
        />
      ))}
    </>
  );
}

function PluginCapabilityOutline({
  props,
  surfaces,
}: {
  props: PluginSurfaceSectionProps;
  surfaces: readonly PluginSurface[];
}) {
  // A configuration surface is still declared — the header links to it — but the
  // configuration region is what renders it, so this region skips it rather than
  // restating its field names beside a link back.
  const declared = pluginDeclaredSurfaces(surfaces, props).filter(
    (surface): surface is TechnicalSurface => !isConfigurationSurface(surface) && surface !== "port",
  );
  const hasRequirements = pluginHasPackageRequirements(props.detail);
  if (declared.length === 0 && !hasRequirements) {
    return <SectionEmptyNote statement={t("plugins.detail.capabilitiesEmpty")} />;
  }
  return (
    <Grid columns="single" gap="0" className="plugin-capabilities-content">
      {declared.map((surface) => {
        const Section = SURFACE_SECTIONS[surface];
        return <Section key={surface} {...props} />;
      })}
      {hasRequirements ? <PackageRequirementSection detail={props.detail} /> : null}
    </Grid>
  );
}
