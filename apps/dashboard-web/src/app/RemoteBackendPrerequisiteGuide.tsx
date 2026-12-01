import { Grid, Row } from "@/primitives/StyleUtilities";
import {
  AndroidLogo,
  AppleLogo,
  LinuxLogo,
  WindowsLogo,
} from "@phosphor-icons/react";
import QRCode from "qrcode";
import {
  useEffect,
  useState,
  type PropsWithChildren,
  type ReactNode,
} from "react";
import { t } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { Button } from "@/primitives/Button";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { hint } from "@/primitives/tooltip";

export enum RemoteDeviceKind {
  Ios = "ios",
  Android = "android",
  Windows = "windows",
  Macos = "macos",
  Linux = "linux",
}

// How a device kind actually completes Tailscale sign-in: a GUI platform's
// installed app prompts for it automatically, while Linux has no such
// prompt and requires running `tailscale up` in a terminal.
enum SignInMethod {
  App = "app",
  Cli = "cli",
}

enum PrerequisiteStage {
  SelectDevice = "select-device",
  Install = "install",
  SignIn = "sign-in",
  VerifyDevice = "verify-device",
  Ready = "ready",
}

// The fixed order the progress rail walks. Hoisted so both the render loop and
// the "how far along is the operator" lookup below read the same sequence.
const PROGRESS_STAGES: readonly PrerequisiteStage[] = [
  PrerequisiteStage.SelectDevice,
  PrerequisiteStage.Install,
  PrerequisiteStage.SignIn,
  PrerequisiteStage.VerifyDevice,
  PrerequisiteStage.Ready,
];

// The accessible name for a completed step's return button. Ready never
// appears here — it is the last stage, so it is never "completed" — but the
// map stays total (one entry per stage) rather than partial, so no reader
// needs a fallback branch to reach for its Ready arm.
const RETURN_TO_STAGE_LABEL_KEY: Readonly<Record<PrerequisiteStage, TranslationKey>> =
  Object.freeze({
    [PrerequisiteStage.SelectDevice]: "app.remoteBackendGuide.chooseDeviceTitle",
    [PrerequisiteStage.Install]: "app.remoteBackendGuide.installTitle",
    [PrerequisiteStage.SignIn]: "app.remoteBackendGuide.signInTitle",
    [PrerequisiteStage.VerifyDevice]: "app.remoteBackendGuide.verifyDeviceTitle",
    [PrerequisiteStage.Ready]: "app.remoteBackendGuide.progressLabel",
  });

type RemoteDeviceOption = {
  kind: RemoteDeviceKind;
  label: string;
  downloadUrl: string;
  icon: ReactNode;
  signInMethod: SignInMethod;
};

const DEVICE_OPTIONS: Readonly<Record<RemoteDeviceKind, RemoteDeviceOption>> = {
  [RemoteDeviceKind.Ios]: {
    kind: RemoteDeviceKind.Ios,
    label: "iPhone / iPad",
    downloadUrl: "https://tailscale.com/download/ios",
    icon: <AppleLogo size={17} weight="bold" />,
    signInMethod: SignInMethod.App,
  },
  [RemoteDeviceKind.Android]: {
    kind: RemoteDeviceKind.Android,
    label: "Android",
    downloadUrl: "https://tailscale.com/download/android",
    icon: <AndroidLogo size={17} weight="bold" />,
    signInMethod: SignInMethod.App,
  },
  [RemoteDeviceKind.Windows]: {
    kind: RemoteDeviceKind.Windows,
    label: "Windows",
    downloadUrl: "https://tailscale.com/download/windows",
    icon: <WindowsLogo size={17} weight="bold" />,
    signInMethod: SignInMethod.App,
  },
  [RemoteDeviceKind.Macos]: {
    kind: RemoteDeviceKind.Macos,
    label: "macOS",
    downloadUrl: "https://tailscale.com/download/mac",
    icon: <AppleLogo size={17} weight="bold" />,
    signInMethod: SignInMethod.App,
  },
  [RemoteDeviceKind.Linux]: {
    kind: RemoteDeviceKind.Linux,
    label: "Linux",
    downloadUrl: "https://tailscale.com/download/linux",
    icon: <LinuxLogo size={17} weight="bold" />,
    signInMethod: SignInMethod.Cli,
  },
};

/**
 * One presentation for every value the operator has to match character by
 * character against what Tailscale shows them — the tailnet account and the
 * backend host. `--role-chip-size` is the token role for data chips (ids,
 * files), which is what these are; `<code>` stays reserved for text the
 * operator types or copies, such as `tailscale up` and the Dashboard URL.
 */
export function IdentityValue({ children }: { children: string }) {
  return <span className="chip chip--mono identity-value">{children}</span>;
}

export function PurposeQrCode({
  label,
  url,
}: {
  label: string;
  url: string;
}) {
  const [image, setImage] = useState("");
  const [generationFailed, setGenerationFailed] = useState(false);
  const { copied, copy } = useCopyToClipboard();

  useEffect(() => {
    let active = true;
    setImage("");
    setGenerationFailed(false);
    void QRCode.toDataURL(url, {
      errorCorrectionLevel: "M",
      margin: 1,
      scale: 7,
    }).then((nextImage) => {
      if (active) {
        setImage(nextImage);
      }
    }).catch(() => {
      if (active) {
        setGenerationFailed(true);
      }
    });
    return () => {
      active = false;
    };
  }, [url]);

  return (
    <Grid columns="implicit" gap="normal" className="purpose-qr">
      <Button
        aria-label={t("app.remoteBackendGuide.copyQrValue", { label })}
        className="purpose-qr-panel"
        onClick={() => copy(url)}
        {...hint(url)}
        variant="row"
      >
        <Grid as="span" columns="implicit" className="purpose-qr-frame">
          {image ? (
            <img
              alt={t("app.remoteBackendGuide.qrAlt", { label })}
              src={image}
            />
          ) : (
            <span />
          )}
        </Grid>
        <strong>{label}</strong>
        <small className="purpose-qr-hint">
          {copied
            ? t("app.remoteBackendGuide.valueCopied")
            : t("app.remoteBackendGuide.scanOrCopy")}
        </small>
      </Button>
      {generationFailed ? (
        <FailureNote failure={t("app.remoteBackendGuide.qrGenerationFailed")} />
      ) : null}
    </Grid>
  );
}

export function RemoteBackendPrerequisiteGuide({
  children,
  className,
}: PropsWithChildren<{
  className: string;
}>) {
  const [stage, setStage] = useState(PrerequisiteStage.SelectDevice);
  const [deviceKind, setDeviceKind] = useState<RemoteDeviceKind | null>(null);
  const device =
    deviceKind === null ? null : DEVICE_OPTIONS[deviceKind];

  function selectDevice(kind: RemoteDeviceKind) {
    setDeviceKind(kind);
    setStage(PrerequisiteStage.Install);
  }

  function restart() {
    setDeviceKind(null);
    setStage(PrerequisiteStage.SelectDevice);
  }

  return (
    <Grid columns="implicit" gap="normal" className={`${className} remote-backend-onboarding`}>
      <Grid as="ol" columns="implicit" gap="tight"
        aria-label={t("app.remoteBackendGuide.progressLabel")}
        className="remote-backend-progress"
      >
        {PROGRESS_STAGES.map((progressStage, index) => {
          const isCurrent = stage === progressStage;
          // A step is reachable again only once it has been passed: the
          // current step is already where the operator is, and a step ahead
          // has not been earned yet (its section requires state — a chosen
          // device — that later stages may not have produced).
          const isCompleted = PROGRESS_STAGES.indexOf(stage) > index;
          return (
            <li
              aria-current={isCurrent ? "step" : undefined}
              className={isCurrent ? "is-active" : ""}
              key={progressStage}
            >
              {isCompleted ? (
                <Button
                  aria-label={t(RETURN_TO_STAGE_LABEL_KEY[progressStage])}
                  onClick={() => setStage(progressStage)}
                  variant="row"
                >
                  {index + 1}
                </Button>
              ) : (
                <span aria-disabled="true">{index + 1}</span>
              )}
            </li>
          );
        })}
      </Grid>

      {stage === PrerequisiteStage.SelectDevice ? (
        <Grid as="section" columns="implicit" gap="normal" className="remote-backend-stage">
          <strong>{t("app.remoteBackendGuide.chooseDeviceTitle")}</strong>
          <p>{t("app.remoteBackendGuide.chooseDeviceDetail")}</p>
          <Grid columns="implicit" gap="tight" className="remote-device-options">
            {Object.values(DEVICE_OPTIONS).map((option) => (
              <Button
                key={option.kind}
                onClick={() => selectDevice(option.kind)}
                variant="secondary"
              >
                {option.icon}
                {option.label}
              </Button>
            ))}
          </Grid>
        </Grid>
      ) : null}

      {stage === PrerequisiteStage.Install && device !== null ? (
        <Grid as="section" columns="implicit" gap="normal" className="remote-backend-stage">
          <span className="kicker">
            {t("app.remoteBackendGuide.installKicker", {
              device: device.label,
            })}
          </span>
          <strong>{t("app.remoteBackendGuide.installTitle")}</strong>
          <p>{t("app.remoteBackendGuide.installDetail")}</p>
          <a
            className="btn btn--primary remote-backend-install-link"
            href={device.downloadUrl}
            rel="noopener noreferrer"
            target="_blank"
          >
            {t("app.remoteBackendGuide.downloadTailscale")}
          </a>
          <Row align="center" gap="tight" wrap="wrap" className="remote-backend-stage-actions">
            <Button onClick={restart} variant="secondary">
              {t("app.remoteBackendGuide.changeDevice")}
            </Button>
            <Button
              onClick={() => setStage(PrerequisiteStage.SignIn)}
              variant="primary"
            >
              {t("app.remoteBackendGuide.installedConfirmation")}
            </Button>
          </Row>
        </Grid>
      ) : null}

      {stage === PrerequisiteStage.SignIn && device !== null ? (
        <Grid as="section" columns="implicit" gap="normal" className="remote-backend-stage">
          <strong>{t("app.remoteBackendGuide.signInTitle")}</strong>
          <p>{t("app.remoteBackendGuide.signInDetail")}</p>
          {device.signInMethod === SignInMethod.Cli ? (
            <>
              <p>{t("app.remoteBackendGuide.signInCliGuidance")}</p>
              <code>{t("app.remoteBackendGuide.signInCliCommand")}</code>
            </>
          ) : (
            <p>{t("app.remoteBackendGuide.signInAppGuidance")}</p>
          )}
          <Row align="center" gap="tight" wrap="wrap" className="remote-backend-stage-actions">
            <Button onClick={restart} variant="secondary">
              {t("app.remoteBackendGuide.changeDevice")}
            </Button>
            <Button
              onClick={() => setStage(PrerequisiteStage.VerifyDevice)}
              variant="primary"
            >
              {t("app.remoteBackendGuide.signInConfirmation")}
            </Button>
          </Row>
        </Grid>
      ) : null}

      {stage === PrerequisiteStage.VerifyDevice ? (
        <Grid as="section" columns="implicit" gap="normal" className="remote-backend-stage">
          <strong>{t("app.remoteBackendGuide.verifyDeviceTitle")}</strong>
          <p>{t("app.remoteBackendGuide.verifyDeviceDetail")}</p>
          <Row align="center" gap="tight" wrap="wrap" className="remote-backend-stage-actions">
            <Button onClick={restart} variant="secondary">
              {t("app.remoteBackendGuide.changeDevice")}
            </Button>
            <Button
              onClick={() => setStage(PrerequisiteStage.Ready)}
              variant="primary"
            >
              {t("app.remoteBackendGuide.deviceVisibleConfirmation")}
            </Button>
          </Row>
        </Grid>
      ) : null}

      {stage === PrerequisiteStage.Ready ? (
        <Grid as="section" columns="implicit" gap="normal" className="remote-backend-stage">
          {children}
          <Button onClick={restart} variant="secondary">
            {t("app.remoteBackendGuide.startOver")}
          </Button>
        </Grid>
      ) : null}
    </Grid>
  );
}
