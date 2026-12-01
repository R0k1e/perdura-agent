import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { useId } from "react";
import type {
  PluginBindingsViewOutput,
  DashboardPluginCatalogFamilyViewOutput,
} from "@/generated/ui/schemas";
import { localizedText, t } from "@/infra/i18n";
import type { TranslationKey } from "@/infra/i18n";
import { LeafCard } from "@/primitives/LeafCard";
import { StatusDot } from "@/primitives/StatusDot";
import type { StatusTone } from "@/primitives/StatusDot";
import {
  groupPluginFamiliesByType,
  pluginInstanceStatus,
  pluginTypeLabel,
} from "./PluginsRouteFilterOptions";
import type { PluginInstanceStatus } from "./PluginsRouteFilterOptions";
import { resolveExactVersion } from "./pluginDetailModel";

export function builtinDisplayName(name: string): string | null {
  switch (name) {
    case "claude-code-provider": return t("plugins.builtinNames.claudeCode");
    case "email": return t("plugins.builtinNames.email");
    case "feishu": return t("plugins.builtinNames.feishu");
    case "im": return t("plugins.builtinNames.im");
    default: return null;
  }
}

/**
 * Enabled is the settled state and says nothing; a row speaks only when its
 * package needs something or is off.
 */
const INSTANCE_STATUS_PRESENTATION = {
  refused: { label: "plugins.detail.refusedStatus", tone: "danger" },
  enabled: null,
  configuration_required: { label: "plugins.detail.configStateRequired", tone: "attention" },
  load_failed: { label: "plugins.detail.loadStateFailed", tone: "danger" },
  disabled: { label: "plugins.filters.disabled", tone: "neutral" },
} as const satisfies Record<PluginInstanceStatus, { label: TranslationKey; tone: StatusTone } | null>;

/**
 * The shared catalog list, grouped under each package's type. The Instance
 * list states an Instance status from `bindings` only where it is an exception;
 * a Work list states its own binding through `versionLabel` instead, because
 * the Instance status is not its question.
 */
export function PluginCatalogList({
  bindings,
  families,
  onSelect,
  selectedName,
  unavailableNames = [],
  versionLabel,
}: {
  bindings?: PluginBindingsViewOutput;
  families: readonly DashboardPluginCatalogFamilyViewOutput[];
  onSelect: (name: string) => void;
  selectedName: string | null;
  unavailableNames?: readonly string[];
  versionLabel?: (name: string) => string;
}) {
  const groupIdPrefix = useId();
  return (
    <Grid columns="implicit"
      aria-label={t("plugins.catalog.listAria")}
      className="plugin-catalog-list"
      role="listbox"
    >
      {groupPluginFamiliesByType(families).map((group) => {
        const headingId = `${groupIdPrefix}-${group.type}`;
        return (
          <div aria-labelledby={headingId} className="plugin-catalog-group" data-plugin-type={group.type} key={group.type} role="group">
            <Row gap="normal" className="perdura-text-metadata plugin-catalog-group-head" id={headingId}>
              <span>{pluginTypeLabel(group.type)}</span>
              <span className="plugin-catalog-group-count">{group.families.length}</span>
            </Row>
            {group.families.map((family) => {
              const latestVersion = resolveExactVersion(family, family.latest_version);
              if (latestVersion === null) {
                throw new Error(
                  `PluginCatalogList family=${family.name} latest_version=${family.latest_version} is absent from versions`,
                );
              }
              const selected = family.name === selectedName;
              const displayName = latestVersion.artifact_location === "builtin" ? builtinDisplayName(family.name) : null;
              const status = bindings === undefined ? null : INSTANCE_STATUS_PRESENTATION[pluginInstanceStatus(family, bindings)];
              const contextLabel = bindings === undefined ? versionLabel?.(family.name) : undefined;
              return (
                <LeafCard
                  as="button"
                  aria-selected={selected}
                  className="plugin-catalog-row"
                  contentClassName="plugin-catalog-row-content"
                  data-plugin-name={family.name}
                  key={family.name}
                  onClick={() => onSelect(family.name)}
                  role="option"
                  selected={selected}
                >
                  <Cluster as="span" align="baseline" className="plugin-row-identity">
                    <strong className="plugin-row-name">{displayName ?? family.name}</strong>
                    {displayName === null ? null : <Text role="metadata" className="plugin-row-id">{family.name}</Text>}
                  </Cluster>
                  <span className="plugin-row-desc">{localizedText(latestVersion.display_description)}</span>
                  {status !== null || latestVersion.refusal == null ? null : (
                    <Inline as="span" align="center" gap="tight" className="perdura-text-metadata plugin-row-status" data-tone="danger">
                      <StatusDot tone="danger" />
                      {t("plugins.detail.refusedStatus")}
                    </Inline>
                  )}
                  {status === null ? null : (
                    <Inline as="span" align="center" gap="tight" className="perdura-text-metadata plugin-row-status" data-tone={status.tone}>
                      <StatusDot tone={status.tone} />
                      {t(status.label)}
                    </Inline>
                  )}
                  {contextLabel === undefined ? null : <Inline as="span" align="center" gap="tight" className="perdura-text-metadata plugin-row-status">{contextLabel}</Inline>}
                </LeafCard>
              );
            })}
          </div>
        );
      })}
      {unavailableNames.map((name) => <LeafCard as="button" aria-selected={name === selectedName} className="plugin-catalog-row" contentClassName="plugin-catalog-row-content" data-plugin-name={name} key={name} onClick={() => onSelect(name)} role="option" selected={name === selectedName}><Cluster as="span" align="baseline" className="plugin-row-identity"><strong className="plugin-row-name">{name}</strong></Cluster><span className="plugin-row-desc">{t("personal.unavailable")}</span></LeafCard>)}
    </Grid>
  );
}
