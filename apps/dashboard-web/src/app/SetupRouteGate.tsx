import { Grid, Row } from "@/primitives/StyleUtilities";
import { WarningDiamond } from "@phosphor-icons/react";
import { Button } from "@/primitives/Button";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { useEffect } from "react";
import type { PropsWithChildren } from "react";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { useSetupStatusQuery } from "@/domains/setup/setupStatusQuery";
import { useAppServices } from "@/app/providers";
import { useApiReconnecting } from "@/app/useApiReconnecting";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { t } from "@/infra/i18n/t";

// Hard setup gate (owner-ratified): on startup the app stays unusable until
// this machine has a completed setup (one working default model). The gate is
// the single authority on that precondition — nothing downstream may be
// reached before it clears.
//   - phase === undefined (status still loading): render a neutral placeholder
//     rather than flashing the demo behind the gate.
//   - phase !== "complete": keep the app shell mounted as the glass-backdrop
//     context, force the shared setup overlay open, and let OverlayStack block
//     dismissals until setup completes.
//   - phase === "complete": render the gated children.
export function SetupRouteGate({ children }: PropsWithChildren) {
  const shell = useWorkspaceShellStore();
  const setupStatusQuery = useSetupStatusQuery();
  const reconnecting = useApiReconnecting(useAppServices().api);
  const phase = setupStatusQuery.data?.phase;
  const setupRequired = phase !== undefined && phase !== "complete";

  useEffect(() => {
    if (!setupRequired) {
      return;
    }
    shell.setSetupOverlayOpen(true);
  }, [setupRequired, shell]);

  if (setupStatusQuery.isError) {
    return (
      <Grid columns="implicit" className="runtime-boot-screen"><Grid as="article" columns="implicit" gap="tight" role="alert" className="pane-frame pane-body runtime-boot-card">
        <Row align="center" gap="normal" className="runtime-boot-alert"><WarningDiamond aria-hidden="true" size={18} /><strong>{t("setup.setupDemoPage.statusCheckFailed")}</strong></Row>
        <FailureNote failure={setupStatusQuery.error} />
        {reconnecting ? <p role="status">{t("app.apiCredential.reconnecting")}</p> : null}
        <Row align="center" gap="normal" className="runtime-boot-actions"><Button variant="primary" disabled={setupStatusQuery.isFetching} onClick={() => { void setupStatusQuery.refetch(); }}>{t("plugins.catalog.retry")}</Button></Row>
      </Grid></Grid>
    );
  }
  if (phase === undefined) {
    return <Grid columns="implicit" className="runtime-boot-screen"><Grid columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card"><LoadingIndicator showLabel label={t("setup.setupDemoPage.statusChecking")} /></Grid></Grid>;
  }
  return <>{children}</>;
}
