import { Grid, Row } from "@/primitives/StyleUtilities";
import { ArrowClockwise, LinkBreak } from "@phosphor-icons/react";
import type { PropsWithChildren } from "react";
import { useClientConnectionState } from "./clientConnectionState";
import { RemoteOriginField, useRemoteConnectionForm } from "./RemoteConnectionForm";
import { BootAlert, BootCard, BootProgress } from "./RuntimeBootCard";
import { RuntimeHealthGate } from "./RuntimeHealthGate";
import { RemoteBackendPrerequisiteGuide } from "./RemoteBackendPrerequisiteGuide";
import { useAppServices } from "./providers";
import { hasConfiguredConnection } from "@/infra/platform/connectionBook";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";

export function ClientConnectionGate({ children }: PropsWithChildren) {
  const { runtime } = useAppServices();
  const { activeConnection, removeConnection } = useClientConnectionState();
  const form = useRemoteConnectionForm();
  const configured = hasConfiguredConnection(activeConnection);

  if (runtime.mode !== "mobile-app") {
    return <>{children}</>;
  }

  if (!configured) {
    return (
      <BootCard>
        <BootAlert icon={<LinkBreak size={18} weight="bold" />} title={t("app.clientConnectionGate.connectionRequiredTitle")} />
        <p>{t("app.clientConnectionGate.connectionRequiredBody")}</p>
        <p className="status-note">
          {t("app.clientConnectionGate.splitTunnelNote")}
        </p>
        <RemoteBackendPrerequisiteGuide className="runtime-boot-guide">
          <Grid as="form" columns="implicit" gap="tight" className="runtime-boot-form" onSubmit={form.submit}>
            <RemoteOriginField form={form} id="perdura-mobile-origin" label={t("app.clientConnectionGate.urlLabel")} />
            <FailureNote failure={form.failure} />
            <Button disabled={form.blocked} type="submit" variant="primary">
              {form.connecting ? t("app.clientConnectionGate.checkingButton") : t("app.clientConnectionGate.connectButton")}
            </Button>
          </Grid>
        </RemoteBackendPrerequisiteGuide>
      </BootCard>
    );
  }

  return (
    <RuntimeHealthGate
      opensWhen="healthy"
      queryKey={["mobile-app", "health", activeConnection?.apiBaseUrl ?? ""]}
      renderFailure={({ apiRootUrl, failure, refetch }) => (
        <BootCard>
            <BootAlert title={t("app.clientConnectionGate.remoteNotReadyTitle")} />
          <p>{t("app.clientConnectionGate.remoteNotReadyBody")}</p>
          <code>{apiRootUrl}</code>
          <FailureNote failure={failure} />
          <Row align="center" gap="normal" className="runtime-boot-actions">
            <Button onClick={refetch} variant="primary">
              <ArrowClockwise size={15} />
              {t("app.clientConnectionGate.retryHealthCheckButton")}
            </Button>
            <Button
              onClick={() => {
                if (activeConnection !== null) {
                  removeConnection(activeConnection.id);
                }
              }}
              variant="secondary"
            >
              {t("app.clientConnectionGate.replaceConnectionButton")}
            </Button>
          </Row>
        </BootCard>
      )}
      renderLoading={(apiRootUrl) => (
        <BootProgress
          apiRootUrl={apiRootUrl}
          body={t("app.clientConnectionGate.checkingBody")}
          kicker={t("app.clientConnectionGate.modeKicker")}
          title={t("app.clientConnectionGate.checkingTitle")}
        />
      )}
      retry={2}
      retryDelay={800}
    >
      {children}
    </RuntimeHealthGate>
  );
}
