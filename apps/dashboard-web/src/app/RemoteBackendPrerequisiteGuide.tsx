import { Grid, Row } from "@/primitives/StyleUtilities";
import {
  AndroidLogo,
  AppleLogo,
  LinuxLogo,
  WindowsLogo,
} from "@phosphor-icons/react";
import { useState, type PropsWithChildren, type ReactNode } from "react";
import { t } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { Button } from "@/primitives/Button";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { useQrImage } from "@/primitives/useQrImage";
import { hint } from "@/primitives/tooltip";

type RemoteDevice = Readonly<{
  label: string;
  downloadUrl: string;
  icon: ReactNode;
  /** Linux has no app that asks for the sign-in, so it takes a command. */
  signsInByCommand?: true;
}>;

const DEVICES: readonly RemoteDevice[] = [
  { label: "iPhone / iPad", downloadUrl: "https://tailscale.com/download/ios", icon: <AppleLogo size={17} weight="bold" /> },
  { label: "Android", downloadUrl: "https://tailscale.com/download/android", icon: <AndroidLogo size={17} weight="bold" /> },
  { label: "Windows", downloadUrl: "https://tailscale.com/download/windows", icon: <WindowsLogo size={17} weight="bold" /> },
  { label: "macOS", downloadUrl: "https://tailscale.com/download/mac", icon: <AppleLogo size={17} weight="bold" /> },
  { label: "Linux", downloadUrl: "https://tailscale.com/download/linux", icon: <LinuxLogo size={17} weight="bold" />, signsInByCommand: true },
];

/** The steps in order; the last has no confirmation, because it ends in the caller's own form. */
const STEPS: readonly { title: TranslationKey; detail?: TranslationKey; confirm?: TranslationKey }[] = [
  { title: "app.remoteBackendGuide.chooseDeviceTitle", detail: "app.remoteBackendGuide.chooseDeviceDetail" },
  { title: "app.remoteBackendGuide.installTitle", detail: "app.remoteBackendGuide.installDetail", confirm: "app.remoteBackendGuide.installedConfirmation" },
  { title: "app.remoteBackendGuide.signInTitle", detail: "app.remoteBackendGuide.signInDetail", confirm: "app.remoteBackendGuide.signInConfirmation" },
  { title: "app.remoteBackendGuide.verifyDeviceTitle", detail: "app.remoteBackendGuide.verifyDeviceDetail", confirm: "app.remoteBackendGuide.deviceVisibleConfirmation" },
  { title: "app.remoteBackendGuide.progressLabel" },
];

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

const PURPOSE_QR = { scale: 7 };

export function PurposeQrCode({
  label,
  url,
}: {
  label: string;
  url: string;
}) {
  const { image, failure } = useQrImage(url, PURPOSE_QR);
  const { copied, copy } = useCopyToClipboard();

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
      {failure !== null ? (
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
  const [index, setIndex] = useState(0);
  const [device, setDevice] = useState<RemoteDevice | null>(null);
  const step = STEPS[index];

  function restart() {
    setDevice(null);
    setIndex(0);
  }

  return (
    <Grid columns="implicit" gap="normal" className={`${className} remote-backend-onboarding`}>
      <Grid as="ol" columns="implicit" gap="tight"
        aria-label={t("app.remoteBackendGuide.progressLabel")}
        className="remote-backend-progress"
      >
        {STEPS.map(({ title }, at) => (
          <li aria-current={at === index ? "step" : undefined} className={at === index ? "is-active" : ""} key={title}>
            {/* Only a passed step can be returned to: a later one still needs what this one asks. */}
            {at < index
              ? <Button aria-label={t(title)} onClick={() => setIndex(at)} variant="row">{at + 1}</Button>
              : <span aria-disabled="true">{at + 1}</span>}
          </li>
        ))}
      </Grid>
      <Grid as="section" columns="implicit" gap="normal" className="remote-backend-stage">
        {step?.detail === undefined ? <>
          {children}
          <Button onClick={restart} variant="secondary">{t("app.remoteBackendGuide.startOver")}</Button>
        </> : <>
          {index === 1 ? <span className="kicker">{t("app.remoteBackendGuide.installKicker", { device: device?.label ?? "" })}</span> : null}
          <strong>{t(step.title)}</strong>
          <p>{t(step.detail)}</p>
          {index === 0 ? (
            <Grid columns="implicit" gap="tight" className="remote-device-options">
              {DEVICES.map((option) => (
                <Button key={option.label} onClick={() => { setDevice(option); setIndex(1); }} variant="secondary">
                  {option.icon}
                  {option.label}
                </Button>
              ))}
            </Grid>
          ) : null}
          {index === 1 ? (
            <a className="btn btn--primary remote-backend-install-link" href={device?.downloadUrl} rel="noopener noreferrer" target="_blank">
              {t("app.remoteBackendGuide.downloadTailscale")}
            </a>
          ) : null}
          {index !== 2 ? null : device?.signsInByCommand ? <>
            <p>{t("app.remoteBackendGuide.signInCliGuidance")}</p>
            <code>{t("app.remoteBackendGuide.signInCliCommand")}</code>
          </> : <p>{t("app.remoteBackendGuide.signInAppGuidance")}</p>}
          {step.confirm === undefined ? null : (
            <Row align="center" gap="tight" wrap="wrap" className="remote-backend-stage-actions">
              <Button onClick={restart} variant="secondary">{t("app.remoteBackendGuide.changeDevice")}</Button>
              <Button onClick={() => setIndex(index + 1)} variant="primary">{t(step.confirm)}</Button>
            </Row>
          )}
        </>}
      </Grid>
    </Grid>
  );
}
