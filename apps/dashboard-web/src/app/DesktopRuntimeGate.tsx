import { Grid, Row } from "@/primitives/StyleUtilities";
import { ArrowClockwise, WarningDiamond } from "@phosphor-icons/react";
import { useState, type PropsWithChildren, type ReactNode } from "react";
import { z } from "zod";
import { useClientConnectionState } from "./clientConnectionState";
import { RuntimeHealthGate } from "./RuntimeHealthGate";
import { RemoteBackendPrerequisiteGuide } from "./RemoteBackendPrerequisiteGuide";
import { useAppServices } from "./providers";
import { HealthItemList } from "@/primitives/HealthItemList";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { FailureDetails, failureDiagnosticText, FailureNote } from "@/infra/platform/failurePresentation";
import { ClientConnectionKind } from "@/infra/platform/connectionBook";
import {
  runtimeOutputText,
  type DesktopRuntimeExit,
  type DesktopRuntimeStatus,
} from "@/infra/platform/desktopRuntime";

function describeExit(exit: DesktopRuntimeExit): string {
  if (exit.code !== null) {
    return t("app.desktopRuntimeGate.exitCode", { code: String(exit.code) });
  }
  if (exit.signal !== null) {
    return t("app.desktopRuntimeGate.exitSignal", { signal: String(exit.signal) });
  }
  return t("app.desktopRuntimeGate.exitUnknown");
}

function RuntimeOutput({ status }: { status: DesktopRuntimeStatus }) {
  const text = runtimeOutputText(status);
  if (text.length === 0) {
    return null;
  }
  return (
    <Grid columns="implicit" gap="normal" className="runtime-boot-stream-group">
      <strong>{t("app.desktopRuntimeGate.runtimeOutputTitle")}</strong>
      <pre className="runtime-boot-stream" tabIndex={0}>
        {text}
      </pre>
    </Grid>
  );
}

function RemoteConnectionForm() {
  const { addRemoteConnection } = useClientConnectionState();
  const [remoteOrigin, setRemoteOrigin] = useState("");
  const [remoteError, setRemoteError] = useState<unknown>(null);
  const [connectingRemote, setConnectingRemote] = useState(false);
  return (
    <RemoteBackendPrerequisiteGuide className="runtime-boot-guide">
      <Grid as="form" columns="implicit" gap="tight"
        className="runtime-boot-form"
        onSubmit={(event) => {
          event.preventDefault();
          setRemoteError(null);
          setConnectingRemote(true);
          void addRemoteConnection(remoteOrigin)
            .catch((error: unknown) => {
              setRemoteError(error);
            })
            .finally(() => setConnectingRemote(false));
        }}
      >
        <label htmlFor="desktop-remote-backend">
          {t("app.desktopRuntimeGate.remoteUrlLabel")}
        </label>
        <input
          id="desktop-remote-backend"
          autoComplete="url"
          inputMode="url"
          placeholder={t("app.remoteBackendGuide.urlPlaceholder")}
          value={remoteOrigin}
          onChange={(event) => setRemoteOrigin(event.target.value)}
        />
        <Button
          disabled={connectingRemote || remoteOrigin.trim().length === 0}
          type="submit"
          variant="secondary"
        >
          {connectingRemote
            ? t("app.desktopRuntimeGate.validatingRemote")
            : t("app.desktopRuntimeGate.connectRemote")}
        </Button>
      </Grid>
      <FailureNote failure={remoteError} />
    </RemoteBackendPrerequisiteGuide>
  );
}

function BootCard({ children }: { children: ReactNode }) {
  return (
    <Grid columns="implicit" className="runtime-boot-screen">
      <Grid as="article" columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card">{children}</Grid>
    </Grid>
  );
}

function BootAlert({ title }: { title: string }) {
  return (
    <Row align="center" gap="normal" className="runtime-boot-alert">
      <WarningDiamond size={18} weight="bold" />
      <strong>{title}</strong>
    </Row>
  );
}

const allowOpeningFailure = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("not_in_applications") }),
  z.object({ kind: z.literal("command_failed"), detail: z.string() }),
]);

function AllowOpeningFailureNote({ failure }: { failure: unknown }) {
  const stated = allowOpeningFailure.safeParse(failure);
  if (stated.success && stated.data.kind === "not_in_applications") {
    return <FailureNote failure={t("app.desktopRuntimeGate.notInApplications")} />;
  }
  return (
    <FailureNote failure={t("app.desktopRuntimeGate.allowOpeningFailed")}>
      <FailureDetails
        evidence={
          stated.success && stated.data.kind === "command_failed"
            ? stated.data.detail
            : failureDiagnosticText(failure)
        }
      />
    </FailureNote>
  );
}

/** The app quits when this succeeds, so only a failure has anything to show. */
function AllowOpening() {
  const [failure, setFailure] = useState<unknown>(null);
  const [allowing, setAllowing] = useState(false);
  return (
    <>
      <Row align="center" gap="normal" className="runtime-boot-actions">
        <Button
          disabled={allowing}
          onClick={() => {
            setFailure(null);
            setAllowing(true);
            void import("@tauri-apps/api/core")
              .then((core) => core.invoke("clear_download_quarantine"))
              .catch((error: unknown) => setFailure(error))
              .finally(() => setAllowing(false));
          }}
          variant="primary"
        >
          {t("app.desktopRuntimeGate.allowOpeningButton")}
        </Button>
      </Row>
      {failure === null ? null : <AllowOpeningFailureNote failure={failure} />}
    </>
  );
}

/**
 * The desktop app's local entry is the Runtime named by the shell: the child
 * it started, or a same-version Host it attached to. A translocated launch is
 * a refusal. An owned child exiting is a failure. An attached origin is not.
 */
export function DesktopRuntimeGate({ children }: PropsWithChildren) {
  const { runtime } = useAppServices();
  const { activeConnection, desktopRuntimeStatus: status } = useClientConnectionState();
  const localSelected =
    runtime.mode === "desktop-app" &&
    activeConnection?.kind === ClientConnectionKind.Local;

  if (!localSelected) {
    return <>{children}</>;
  }

  if (status.refusal?.kind === "translocated") {
    return (
      <BootCard>
        <BootAlert title={t("app.desktopRuntimeGate.translocatedTitle")} />
        <p>{t("app.desktopRuntimeGate.translocatedBody")}</p>
        <AllowOpening />
        <p>{t("app.desktopRuntimeGate.translocatedReopen")}</p>
      </BootCard>
    );
  }

  if (status.refusal?.kind === "version_mismatch") {
    return (
      <BootCard>
        <BootAlert title={t("app.desktopRuntimeGate.versionMismatchTitle")} />
        <p>{t("app.desktopRuntimeGate.versionMismatchBody")}</p>
      </BootCard>
    );
  }

  if (status.attachedOrigin) {
    return (
      <RuntimeHealthGate
        enabled
        opensWhen="answered"
        profile="startup"
        queryKey={["desktop-runtime", "health", status.attachedOrigin]}
        renderFailure={({ apiRootUrl, failure, refetch, report }) => (
          <BootCard>
            <BootAlert title={t("app.desktopRuntimeGate.failureTitle")} />
            <p>{t("app.desktopRuntimeGate.failureBody")}</p>
            <code>{apiRootUrl}</code>
            <FailureNote failure={failure} />
            <HealthItemList items={report?.items ?? []} />
            <Row align="center" gap="normal" className="runtime-boot-actions">
              <Button onClick={refetch} variant="primary">
                <ArrowClockwise size={15} />
                {t("app.desktopRuntimeGate.retryButton")}
              </Button>
            </Row>
          </BootCard>
        )}
        renderLoading={(apiRootUrl) => (
          <BootCard>
            <LoadingIndicator
              label={t("app.desktopRuntimeGate.startingTitle")}
              size="lg"
            />
            <span className="kicker">{t("app.desktopRuntimeGate.modeKicker")}</span>
            <h1>{t("app.desktopRuntimeGate.startingTitle")}</h1>
            <p>{t("app.desktopRuntimeGate.startingBody")}</p>
            <code>{apiRootUrl}</code>
          </BootCard>
        )}
        retry
        retryDelay={1000}
      >
        {children}
      </RuntimeHealthGate>
    );
  }

  if (status.exit !== null) {
    return (
      <BootCard>
        <BootAlert title={t("app.desktopRuntimeGate.exitedTitle")} />
        <p>{t("app.desktopRuntimeGate.exitedBody")}</p>
        <code>{describeExit(status.exit)}</code>
        <RuntimeOutput status={status} />
        <p>{t("app.desktopRuntimeGate.exitedReopen")}</p>
        <RemoteConnectionForm />
      </BootCard>
    );
  }

  return (
    <RuntimeHealthGate
      enabled
      opensWhen="answered"
      profile="startup"
      queryKey={["desktop-runtime", "health"]}
      renderFailure={({ apiRootUrl, failure, refetch, report }) => (
        <BootCard>
          <BootAlert title={t("app.desktopRuntimeGate.failureTitle")} />
          <p>{t("app.desktopRuntimeGate.failureBody")}</p>
          <code>{apiRootUrl}</code>
          <FailureNote failure={failure} />
          <HealthItemList items={report?.items ?? []} />
          <RuntimeOutput status={status} />
          <Row align="center" gap="normal" className="runtime-boot-actions">
            <Button onClick={refetch} variant="primary">
              <ArrowClockwise size={15} />
              {t("app.desktopRuntimeGate.retryButton")}
            </Button>
          </Row>
          <RemoteConnectionForm />
        </BootCard>
      )}
      renderLoading={(apiRootUrl) => (
        <BootCard>
          <LoadingIndicator
            label={t("app.desktopRuntimeGate.startingTitle")}
            size="lg"
          />
          <span className="kicker">{t("app.desktopRuntimeGate.modeKicker")}</span>
          <h1>{t("app.desktopRuntimeGate.startingTitle")}</h1>
          <p>{t("app.desktopRuntimeGate.startingBody")}</p>
          <code>{apiRootUrl}</code>
        </BootCard>
      )}
      retry
      retryDelay={1000}
    >
      {children}
    </RuntimeHealthGate>
  );
}
