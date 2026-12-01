import { Grid, Text } from "@/primitives/StyleUtilities";
import { useLayoutEffect, useRef } from "react";
import type { ReactNode } from "react";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { ProductSectionHeading } from "@/shell/ProductPage";
import { t } from "@/infra/i18n/t";

/**
 * The Instance list states its scope in a note below the list, so its header
 * is the title and its action alone; a Work list states its scope up front.
 */
export function PluginSettingsBrowser({ scope, detailOpen, actions, toolbar, list, detail }: {
  scope: "instance" | "context" | "run";
  detailOpen: boolean;
  actions?: ReactNode;
  toolbar?: ReactNode;
  list: ReactNode;
  detail: ReactNode;
}) {
  const shellRef = useRef<HTMLDivElement>(null);
  // A row is often reached by scrolling the list, so the detail that replaces
  // it would open part-way down with its back link scrolled away. Bring the
  // shell's top back into view when it is above the scroll margin the
  // stylesheet declares for it.
  useLayoutEffect(() => {
    const shell = shellRef.current;
    if (!detailOpen || shell === null) {
      return;
    }
    if (shell.getBoundingClientRect().top < Number.parseFloat(getComputedStyle(shell).scrollMarginTop)) {
      shell.scrollIntoView({ block: "start" });
    }
  }, [detailOpen]);
  return <Grid columns="implicit" className="plugins-shell" data-compact-detail-open={detailOpen} ref={shellRef}>
    {detailOpen ? null : <Grid as="header" columns="single" className="plugin-settings-header">
    <ProductSectionHeading actions={actions} title={t(scope === "instance" ? "plugins.settings.instanceTitle" : "plugins.settings.contextTitle")} />
    {scope === "instance" ? null : <Text as="p" role="metadata" className="plugin-settings-scope">{t(scope === "run" ? "plugins.settings.frozenHelp" : "plugins.settings.contextHelp")}</Text>}
    {toolbar}
    </Grid>}
    <SplitSurface className="plugin-rail-detail" compactMode="master-detail" detailOpen={detailOpen}>
      <SplitSurfacePane className="plugin-catalog-pane" kind="rail" label={t("plugins.catalog.listAria")}><div className="plugin-catalog-scroll">{list}</div></SplitSurfacePane>
      <SplitSurfacePane className="plugin-detail-region" kind="detail" label={t("plugins.detail.filteredEmpty")}>{detail}</SplitSurfacePane>
    </SplitSurface>
  </Grid>;
}
