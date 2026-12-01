import { Trash } from "@phosphor-icons/react";
import { useState } from "react";
import type { PluginBindingsViewOutput, DashboardPluginCatalogFamilyViewOutput } from "@/generated/ui/schemas";
import { localizedText, t } from "@/infra/i18n";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { Button } from "@/primitives/Button";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { RadioControl } from "@/primitives/RadioControl";
import { PluginDetailSection } from "./PluginDetailSection";
import { pluginArtifactLocationLabel, pluginSurfaceLabel } from "./PluginsRouteFilterOptions";
import { resolvePluginBinding } from "./pluginDetailModel";
import { CorePluginLabel } from "./CorePluginLabel";

export function PluginBindingMatrix({ bindings, busyKey, family, onActivate, onDeactivate, onDeleteVersion }: {
  bindings: PluginBindingsViewOutput;
  busyKey: string | null;
  family: DashboardPluginCatalogFamilyViewOutput;
  onActivate: (version: string) => Promise<void>;
  onDeactivate: () => Promise<void>;
  onDeleteVersion: (version: string) => Promise<void>;
}) {
  const [pendingVersion, setPendingVersion] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<string | null>(null);
  const binding = resolvePluginBinding(bindings, family.name);
  const busy = busyKey !== null;
  function choose(version: string) {
    if (version === binding?.version) return;
    if (binding === null) void onActivate(version);
    else setPendingVersion(version);
  }
  return <PluginDetailSection headingId="plugin-bindings-heading" title={t("plugins.detail.actions")}>
    {binding === null ? <Button variant="primary" size="sm" disabled={busy} onClick={() => choose(family.latest_version)}>{t("plugins.detail.enable")}</Button> : family.versions.some((version) => version.core) ? <CorePluginLabel /> : family.versions.some((version) => version.artifact_location === "builtin") ? null : <Button variant="secondary" size="sm" disabled={busy} onClick={() => { void onDeactivate(); }}>{t("plugins.detail.unbindHere")}</Button>}
    <DisclosurePanel className="plugin-version-details" summary={t("plugins.detail.activationAndVersion")}>
    <table className="plugin-binding-matrix"><thead><tr><th scope="col">{t("plugins.detail.versionColumn")}</th><th scope="col">{t("plugins.scope.instance")}</th></tr></thead><tbody>{family.versions.map((version) => <tr key={version.version} data-version={version.version}>
      <th scope="row"><strong>{t("plugins.catalog.version", { version: version.version })}</strong><p className="plugin-row-desc">{localizedText(version.display_description)}</p><small>{version.surfaces.map(pluginSurfaceLabel).join(", ")} · {pluginArtifactLocationLabel(version.artifact_location)}</small></th>
      <td><RadioControl checked={binding?.version === version.version} disabled={busy} name={`plugin-binding-${family.name}`} value={version.version} onChange={() => choose(version.version)} aria-label={t("plugins.catalog.version", { version: version.version })} />
        {version.removable && family.versions.length > 1 ? <Button variant="icon" disabled={busy} aria-label={t("plugins.detail.deleteVersionAria", { name: family.name, version: version.version })} onClick={() => setPendingDelete(version.version)}><Trash aria-hidden="true" size={15} /></Button> : null}</td>
    </tr>)}</tbody></table>
    </DisclosurePanel>
    <ConfirmDialog open={pendingVersion !== null} title={t("plugins.detail.switchVersionTitle")} detail={t("plugins.detail.switchVersionDetail", { scope: t("plugins.scope.instance"), from: binding?.version ?? "", to: pendingVersion ?? "" })} confirmLabel={t("plugins.detail.switchVersionConfirm")} working={busy} onCancel={() => setPendingVersion(null)} onConfirm={() => { const version = pendingVersion; if (version !== null) { setPendingVersion(null); void onActivate(version); } }} />
    <ConfirmDialog open={pendingDelete !== null} title={t("plugins.detail.deleteVersionConfirmTitle")} detail={t("plugins.detail.deleteVersionConfirmDetail", { name: family.name, version: pendingDelete ?? "" })} confirmLabel={t("plugins.detail.deleteVersionConfirm")} working={busy} onCancel={() => setPendingDelete(null)} onConfirm={() => { const version = pendingDelete; if (version !== null) { setPendingDelete(null); void onDeleteVersion(version); } }} />
  </PluginDetailSection>;
}
