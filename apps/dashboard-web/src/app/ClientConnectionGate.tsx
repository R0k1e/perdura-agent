import { Grid, Row } from "@/primitives/StyleUtilities";
import { ArrowClockwise, LinkBreak, WarningDiamond } from "@phosphor-icons/react";
import type { PropsWithChildren } from "react";
import { useState } from "react";
import { useClientConnectionState } from "./clientConnectionState";
import { RuntimeHealthGate } from "./RuntimeHealthGate";
import { RemoteBackendPrerequisiteGuide } from "./RemoteBackendPrerequisiteGuide";
import { useAppServices } from "./providers";
import { hasConfiguredConnection } from "@/infra/platform/connectionBook";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";

export function ClientConnectionGate({ children }: PropsWithChildren) {
  const { runtime } = useAppServices();
  const {
    activeConnection,
    addRemoteConnection,
    removeConnection,
  } = useClientConnectionState();
  const [origin, setOrigin] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [saving, setSaving] = useState(false);
  const configured = hasConfiguredConnection(activeConnection);

  if (runtime.mode !== "mobile-app") {
    return <>{children}</>;
  }

  if (!configured) {
    return (
      <Grid columns="implicit" className="runtime-boot-screen">
        <Grid as="article" columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card">
          <Row align="center" gap="normal" className="runtime-boot-alert"><LinkBreak size={18} weight="bold" /><strong>{t("app.clientConnectionGate.connectionRequiredTitle")}</strong></Row>
          <p>{t("app.clientConnectionGate.connectionRequiredBody")}</p>
          <p className="status-note">
            {t("app.clientConnectionGate.splitTunnelNote")}
          </p>
          <RemoteBackendPrerequisiteGuide className="runtime-boot-guide">
            <Grid as="form" columns="implicit" gap="tight"
              className="runtime-boot-form"
              onSubmit={(event) => {
                event.preventDefault();
                setError(null);
                setSaving(true);
                void addRemoteConnection(origin).catch((cause: unknown) => {
                  setError(cause);
                }).finally(() => setSaving(false));
              }}
            >
              <label htmlFor="perdura-mobile-origin">{t("app.clientConnectionGate.urlLabel")}</label>
              <input
                id="perdura-mobile-origin"
                autoComplete="url"
                inputMode="url"
                placeholder={t("app.remoteBackendGuide.urlPlaceholder")}
                value={origin}
                onChange={(event) => setOrigin(event.target.value)}
              />
              <FailureNote failure={error} />
              <Button disabled={saving || origin.trim().length === 0} type="submit" variant="primary">
                {saving ? t("app.clientConnectionGate.checkingButton") : t("app.clientConnectionGate.connectButton")}
              </Button>
            </Grid>
          </RemoteBackendPrerequisiteGuide>
        </Grid>
      </Grid>
    );
  }

  return (
    <RuntimeHealthGate
      opensWhen="healthy"
      enabled
      profile="startup"
      queryKey={["mobile-app", "health", activeConnection?.apiBaseUrl ?? ""]}
      renderFailure={({ apiRootUrl, failure, refetch }) => (
        <Grid columns="implicit" className="runtime-boot-screen">
          <Grid as="article" columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card">
            <Row align="center" gap="normal" className="runtime-boot-alert">
              <WarningDiamond size={18} weight="bold" />
              <strong>{t("app.clientConnectionGate.remoteNotReadyTitle")}</strong>
            </Row>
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
          </Grid>
        </Grid>
      )}
      renderLoading={(apiRootUrl) => (
        <Grid columns="implicit" className="runtime-boot-screen">
          <Grid as="article" columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card">
            <LoadingIndicator
              label={t("app.clientConnectionGate.checkingTitle")}
              size="lg"
            />
            <span className="kicker">{t("app.clientConnectionGate.modeKicker")}</span>
            <h1>{t("app.clientConnectionGate.checkingTitle")}</h1>
            <p>{t("app.clientConnectionGate.checkingBody")}</p>
            <code>{apiRootUrl}</code>
          </Grid>
        </Grid>
      )}
      retry={2}
      retryDelay={800}
    >
      {children}
    </RuntimeHealthGate>
  );
}
