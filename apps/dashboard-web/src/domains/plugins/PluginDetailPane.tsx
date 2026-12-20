import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { ArrowLeft, DownloadSimple, Trash } from "@phosphor-icons/react";
import { useState, type ReactNode } from "react";
import { getExportPluginPackageUiApiV1PluginsNameVersionPackageGetUrl } from "@/generated/ui/client";
import type {
  PluginBindingsViewOutput,
  DashboardPluginCatalogFamilyViewOutput,
  DashboardPluginCatalogVersionViewOutput,
  PluginSurface,
} from "@/generated/ui/schemas";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { Button } from "@/primitives/Button";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { useDownloadFile } from "@/primitives/useDownloadFile";
import { localizedText, t } from "@/infra/i18n";
import { FailureNote } from "@/infra/platform/failurePresentation";
import type { ApiClient } from "@/infra/platform/apiClient";
import {
  PLUGIN_SURFACE_ORDER,
  pluginArtifactLocationLabel,
  pluginPrimaryType,
  pluginSurfaceLabel,
  pluginTypeLabel,
} from "./PluginsRouteFilterOptions";
import { pluginSurfaceSectionId } from "./capabilities/CapabilityShapes";
import {
  pluginRuntimeStateLabel,
  resolvePluginBinding,
  resolveExactVersion,
} from "./pluginDetailModel";
import { builtinDisplayName } from "./PluginCatalogList";
import { PluginBindingMatrix } from "./PluginBindingMatrix";
import { PluginConfigurationSection } from "./PluginConfigurationSection";
import { PluginCapabilitiesSection } from "./PluginCapabilitiesSection";
import { PluginDependencySection } from "./PluginDependencySection";
import { hint } from "@/primitives/tooltip";

export function PluginDetailPane({
  bindings,
  busyKey,
  connectionId,
  family,
  onActivate,
  onBack,
  onDeactivate,
  onDeletePackage,
  onDeleteVersion,
  routeApi,
}: {
  bindings: PluginBindingsViewOutput;
  busyKey: string | null;
  connectionId: string;
  family: DashboardPluginCatalogFamilyViewOutput;
  onActivate: (version: string) => Promise<void>;
  onBack: () => void;
  onDeactivate: () => Promise<void>;
  onDeletePackage: () => Promise<void>;
  onDeleteVersion: (version: string) => Promise<void>;
  routeApi: ApiClient;
}) {
  const { download, downloading, error: exportError } = useDownloadFile();
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const latestVersion = resolveExactVersion(family, family.latest_version);
  if (latestVersion === null) {
    throw new Error(
      `PluginDetailPane family=${family.name} latest_version=${family.latest_version} is absent from versions`,
    );
  }
  // What actually runs here may be inherited (or blocked by a disablement), so
  // the header reports the effective binding rather than only what this scope
  // holds locally.
  const effective = resolvePluginBinding(bindings, family.name);
  const selectedVersion =
    effective?.version ?? latestVersion.version;
  const selectedPackage = resolveExactVersion(family, selectedVersion) ?? latestVersion;
  // Whole-package delete is atomic, so it is offered only when every version would
  // succeed. A family with a built-in or otherwise pinned version shows no entry.
  const deletableFamily =
    family.versions.length > 0 && family.versions.every((version) => version.removable);
  const deleting = busyKey === `delete-package:${family.name}`;

  // A stored package this build rejects is never loaded or bound: it states why
  // and offers only its removal (PLUGIN-PACKAGE-REFUSAL-001).
  if (selectedPackage.refusal != null) {
    const refusedVersion = selectedPackage.version;
    return (
      <article className="plugin-detail-pane" aria-labelledby="plugin-detail-heading">
        <Grid as="header" columns="single" className="plugin-detail-header">
          <PluginDetailBack onBack={onBack} />
          <Row align="start" gap="normal" className="plugin-detail-title-row">
            <div>
              <h2 id="plugin-detail-heading">{family.name}</h2>
              <Cluster as="p" align="baseline" className="perdura-text-metadata plugin-detail-facts">
                <span className="plugin-version">{t("plugins.catalog.version", { version: refusedVersion })}</span>
              </Cluster>
              {selectedPackage.description ? <p className="plugin-detail-description">{localizedText(selectedPackage.display_description)}</p> : null}
            </div>
          </Row>
        </Grid>
        <Grid as="section" columns="implicit" gap="normal" className="plugin-refused" role="alert">
          <h3>{t("plugins.detail.refusedTitle")}</h3>
          <p>{t("plugins.detail.refusedBody")}</p>
          <p className="plugin-refused-reason">
            <span>{t("plugins.detail.refusedReason")}</span>{" "}
            <code>{selectedPackage.refusal}</code>
          </p>
          {selectedPackage.removable ? (
            <Button
              aria-label={t("plugins.detail.deleteAria", { name: family.name })}
              className="plugin-package-delete"
              disabled={busyKey !== null}
              onClick={() => setConfirmingDelete(true)}
              size="sm"
              variant="secondary"
            >
              <Trash aria-hidden="true" size={14} />
              {busyKey === `delete-version:${family.name}:${refusedVersion}` ? t("plugins.detail.deleting") : t("plugins.detail.delete")}
            </Button>
          ) : null}
        </Grid>
        <ConfirmDialog
          confirmLabel={t("plugins.detail.deleteConfirm")}
          detail={t("plugins.detail.deleteConfirmDetail", { name: family.name })}
          onCancel={() => setConfirmingDelete(false)}
          onConfirm={() => {
            setConfirmingDelete(false);
            void onDeleteVersion(refusedVersion);
          }}
          open={confirmingDelete}
          title={t("plugins.detail.deleteConfirmTitle")}
          working={busyKey !== null}
        />
      </article>
    );
  }

  return (
    <article className="plugin-detail-pane" aria-labelledby="plugin-detail-heading">
      <PluginDetailHeader name={family.name} onBack={onBack} version={selectedPackage} state={<Text as="p" role="prose" tone="loud" className="plugin-effective-state">{describeRuntimeFact(effective)}</Text>} />
      <PluginDependencySection
        connectionId={connectionId}
        key={`${family.name}@${selectedPackage.version}`}
        name={family.name}
        routeApi={routeApi}
        version={selectedPackage.version}
      />
      <PluginConfigurationSection
        connectionId={connectionId}
        name={family.name}
        version={selectedPackage.version}
        routeApi={routeApi}
      />
      <PluginBindingMatrix
        bindings={bindings}
        busyKey={busyKey}
        family={family}
        onActivate={onActivate}
        onDeactivate={onDeactivate}
        onDeleteVersion={onDeleteVersion}
      />
      <DisclosurePanel className="plugin-package-details" summary={t("plugins.detail.packageDetails")}>
        <div className="plugin-package-surfaces">
          {/* Every surface named here has a section below to jump to, because
              both lists are the same PluginSurface order and the body renders a
              section for every surface this line can name. */}
          <Inline as="span" wrap="wrap" className="plugin-detail-surfaces">
            {selectedPackage.surfaces.length === 0
              ? t("plugins.catalog.noSurfaces")
              : orderedPluginSurfaces(selectedPackage.surfaces).map((surface) => (
                  <a
                    aria-label={t("plugins.detail.surfaceJumpAria", {
                      surface: pluginSurfaceLabel(surface),
                    })}
                    href={`#${pluginSurfaceSectionId(surface)}`}
                    key={surface}
                  >
                    {pluginSurfaceLabel(surface)}
                  </a>
                ))}
          </Inline>
        </div>
          <Cluster wrap="nowrap" gap="tight" className="plugin-version-actions">
            <Button
              aria-label={t("plugins.detail.exportAria", {
                name: family.name,
                version: selectedPackage.version,
              })}
              disabled={downloading}
              onClick={() => void download(() => routeApi.fetch(
                getExportPluginPackageUiApiV1PluginsNameVersionPackageGetUrl(
                  family.name,
                  selectedPackage.version,
                ),
              ))}
              size="sm"
              {...hint(t("plugins.detail.exportHint"))}
              variant="secondary"
            >
              <DownloadSimple aria-hidden="true" size={14} />
              {downloading ? t("plugins.detail.exporting") : t("plugins.detail.export")}
            </Button>
            {deletableFamily ? (
              <Button
                aria-label={t("plugins.detail.deleteAria", { name: family.name })}
                className="plugin-package-delete"
                disabled={busyKey !== null}
                onClick={() => setConfirmingDelete(true)}
                size="sm"
                variant="ghost"
              >
                <Trash aria-hidden="true" size={14} />
                {deleting
                  ? t("plugins.detail.deleting")
                  : t("plugins.detail.delete")}
              </Button>
            ) : null}
          </Cluster>
        <FailureNote context={t("plugins.detail.exportFailed")} failure={exportError} />
      </DisclosurePanel>
      <PluginCapabilitiesSection
        connectionId={connectionId}
        name={family.name}
        routeApi={routeApi}
        surfaces={selectedPackage.surfaces}
        version={selectedPackage.version}
      />
      <ConfirmDialog
        confirmLabel={t("plugins.detail.deleteConfirm")}
        detail={t("plugins.detail.deleteConfirmDetail", { name: family.name })}
        onCancel={() => setConfirmingDelete(false)}
        onConfirm={() => {
          setConfirmingDelete(false);
          void onDeletePackage();
        }}
        open={confirmingDelete}
        title={t("plugins.detail.deleteConfirmTitle")}
        working={deleting}
      />
    </article>
  );
}

/** The one way back from a plugin detail to its list, at every width. */
export function PluginDetailBack({ onBack }: { onBack: () => void }) {
  return (
    <Button className="plugin-detail-back" onClick={onBack} size="sm" variant="ghost">
      <ArrowLeft aria-hidden="true" size={16} />
      {t("plugins.detail.back")}
    </Button>
  );
}

/**
 * The head of every plugin detail, Instance or workspace: the way back, the
 * name, the package's standing facts and its description, then the scope's own
 * state line.
 */
export function PluginDetailHeader({
  name,
  onBack,
  state,
  version,
}: {
  name: string;
  onBack: () => void;
  state: ReactNode;
  version: DashboardPluginCatalogVersionViewOutput | null;
}) {
  return (
    <Grid as="header" columns="single" className="plugin-detail-header">
      <PluginDetailBack onBack={onBack} />
      <Row align="start" gap="normal" className="plugin-detail-title-row">
        <div>
          <h2 id="plugin-detail-heading">{version?.artifact_location === "builtin" ? builtinDisplayName(name) ?? name : name}</h2>
          {/* The package's standing identity, kept off the list rows so a
              row speaks only about what needs a reader. */}
          {version === null ? null : (
            <Cluster as="p" align="baseline" className="perdura-text-metadata plugin-detail-facts">
              <span>{name}</span>
              <span className="plugin-version">{t("plugins.catalog.version", { version: version.version })}</span>
              <span>{pluginArtifactLocationLabel(version.artifact_location)}</span>
              <span>{pluginTypeLabel(pluginPrimaryType(version.surfaces))}</span>
            </Cluster>
          )}
          {version === null ? null : <p className="plugin-detail-description">{localizedText(version.display_description)}</p>}
        </div>
      </Row>
      {state}
    </Grid>
  );
}

/** The backend's own surface tuple, read back in the enum's declaration order. */
function orderedPluginSurfaces(
  surfaces: DashboardPluginCatalogVersionViewOutput["surfaces"],
): readonly PluginSurface[] {
  return PLUGIN_SURFACE_ORDER.filter((surface) => surfaces.includes(surface));
}

function describeRuntimeFact(binding: ReturnType<typeof resolvePluginBinding>): string {
  return binding === null ? t("plugins.detail.notActive") : pluginRuntimeStateLabel(binding);
}
