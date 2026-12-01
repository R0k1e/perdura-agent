import { Grid, Stack } from "@/primitives/StyleUtilities";
import { resolveProductUpdateDisplay } from "@/app/productUpdateDisplay";
import { useProductUpdateSummary } from "@/app/useProductUpdateSummary";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { t } from "@/infra/i18n/t";

export function ProductUpdateDialog() {
  const shell = useWorkspaceShellStore();
  const productUpdateSummaryQuery = useProductUpdateSummary();

  const summary = productUpdateSummaryQuery.data;
  const productUpdateDisplay = resolveProductUpdateDisplay(summary);
  if (summary === undefined || productUpdateDisplay === null) {
    return null;
  }

  return (
    <AppDialog
      bodyClassName="perdura-update-dialog-body"
      className="perdura-update-dialog"
      heightTier="document"
      onClose={() => shell.setUpdateDialogOpen(false)}
      open={shell.updateDialogOpen}
      title={t("shell.productUpdateDialog.title")}
    >
      <p>{summary.detail}</p>

      <Grid columns="implicit" gap="normal" className="perdura-update-dialog-meta">
        <div>
          <span>{t("shell.productUpdateDialog.currentLabel")}</span>
          <code>{productUpdateDisplay.currentVersion}</code>
        </div>
        <div>
          <span>{t("shell.productUpdateDialog.latestLabel")}</span>
          <code>{productUpdateDisplay.latestVersionLabel}</code>
        </div>
        {productUpdateDisplay.showBackendVersion ? (
          <div>
            <span>{t("shell.productUpdateDialog.backendLabel")}</span>
            <code>{summary.current_backend_version}</code>
          </div>
        ) : null}
      </Grid>

      <p>{summary.guided_upgrade.summary}</p>
      <Stack as="ul" gap="normal" className="perdura-update-dialog-steps">
        {summary.guided_upgrade.steps.map((step) => (
          <li key={step}>{step}</li>
        ))}
      </Stack>
      {summary.guided_upgrade.primary_command ? (
        <Grid columns="implicit" gap="tight" className="perdura-update-dialog-command">
          <span>{t("shell.productUpdateDialog.primaryCommandLabel")}</span>
          <code>{summary.guided_upgrade.primary_command}</code>
        </Grid>
      ) : null}
      {summary.guided_upgrade.primary_url ? (
        <a
          className="perdura-update-dialog-link"
          href={summary.guided_upgrade.primary_url}
          rel="noopener noreferrer"
          target="_blank"
        >
          {t("shell.productUpdateDialog.openUpgradeLink")}
        </a>
      ) : null}
    </AppDialog>
  );
}
