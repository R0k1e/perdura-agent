import { Grid } from "@/primitives/StyleUtilities";
import { useEffect } from "react";
import { X } from "@phosphor-icons/react";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { ContextDetailLayer } from "@/domains/personal/ContextDetailLayer";
import { WorkExecutionRoute } from "@/domains/personal/WorkCollectionRoutes";
import { WorkApplicationsRoute } from "@/domains/personal/WorkApplicationsRoute";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { preloadSetupOverlay } from "@/app/setupPreload";
import { SetupDemoPage } from "@/domains/setup/SetupDemoPage";
import { useSetupStatusQuery } from "@/domains/setup/setupStatusQuery";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { hint } from "@/primitives/tooltip";

export function OverlayStack() {
  const workspace = useWorkspaceShellStore();
  const setupStatusQuery = useSetupStatusQuery({
    enabled: workspace.setupOverlayOpen,
  });

  useEffect(() => {
    if (!workspace.setupOverlayOpen) {
      return;
    }
    void preloadSetupOverlay();
  }, [workspace.setupOverlayOpen]);

  useEffect(() => {
    if (setupStatusQuery.data === undefined || setupStatusQuery.data.phase === "complete") {
      return;
    }
    if (workspace.setupOverlayOpen) {
      return;
    }
    workspace.setSetupOverlayOpen(true);
  }, [setupStatusQuery.data, workspace]);

  const phase = setupStatusQuery.data?.phase;
  const setupRequired = phase !== undefined && phase !== "complete";
  const overlayOpen = workspace.setupOverlayOpen || setupRequired;

  if (!overlayOpen) {
    return null;
  }

  const canDismiss = phase === "complete" && !setupStatusQuery.isError;

  return (
    <Grid columns="implicit" className="overlay-stack">
      <Grid as="section" columns="implicit"
        aria-label={t("shell.overlayStack.setupAriaLabel")}
        className="setup-overlay-shell"
      >
        {canDismiss ? (
          <Button
            aria-label={t("shell.overlayStack.closeSetup")}
            className="setup-overlay-close"
            onClick={() => workspace.setSetupOverlayOpen(false)}
            {...hint(t("shell.overlayStack.closeSetup"))}
            variant="row"
          >
            <X size={16} />
          </Button>
        ) : null}
        <Grid columns="implicit" className="setup-overlay-body">
          {setupStatusQuery.isError ? (
            <div role="alert">
              <p>{t("setup.setupDemoPage.statusCheckFailed")}</p>
              <Button onClick={() => void setupStatusQuery.refetch()}>
                {t("plugins.catalog.retry")}
              </Button>
            </div>
          ) : (
            <SetupDemoPage />
          )}
        </Grid>
      </Grid>
    </Grid>
  );
}

export function ContextPreviewLayer() {
  const preview = useWorkspaceStore(state => state.preview);
  const { setupOverlayOpen } = useWorkspaceShellStore();
  const setup = useSetupStatusQuery({ enabled: preview !== null });
  const { closePreview, openContext } = useWorkspaceNavigation();
  if (preview === null || setupOverlayOpen || setup.data?.phase !== "complete" || setup.isError) return null;
  if (preview.focus.kind === "inference") return <WorkExecutionRoute target={preview.target} onNavigate={openContext} onClose={closePreview} />;
  const headerActions = <Button variant="secondary" size="sm" onClick={() => openContext({ ...preview.target, inferenceId: null }, "progress")}>{t("personal.openWorkspace")}</Button>;
  return preview.focus.kind === "application"
    ? <AppDialog open onClose={closePreview} title={t("personal.views.applications")} heightTier="document" headerActions={headerActions} peek><WorkApplicationsRoute target={preview.target} applicationId={preview.focus.applicationId} onNavigate={openContext} /></AppDialog>
    : <ContextDetailLayer target={preview.target} page="progress" focus={preview.focus} onNavigate={openContext} onClose={closePreview} headerActions={headerActions} />;
}
