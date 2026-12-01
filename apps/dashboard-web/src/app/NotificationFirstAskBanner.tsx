import { Row } from "@/primitives/StyleUtilities";
import { useEffect, useState, useSyncExternalStore } from "react";
import { X } from "@phosphor-icons/react";
import { t } from "@/infra/i18n/t";
import {
  interactionPopupRecoveryGuide,
  isMacOSDevice,
  readInteractionPopupPermission,
  requestInteractionPopupPermission,
  type PopupPermissionState,
} from "@/infra/notifications/platformInteractionNotifications";
import { Button } from "@/primitives/Button";
import { useAppServices } from "./providers";
import {
  answerNotificationFirstAsk,
  notificationFirstAskPending,
  subscribeNotificationFirstAsk,
} from "./notificationFirstAsk";

/**
 * The one first ask for system notifications, at the top of the app. It shows
 * only while a purpose is pending, this device was never asked, and its
 * platform can still be asked; Enable asks the platform, No thanks is final.
 * After Enable it states what happened and where to change it.
 */
export function NotificationFirstAskBanner() {
  const { runtime } = useAppServices();
  const pending = useSyncExternalStore(subscribeNotificationFirstAsk, notificationFirstAskPending, () => false);
  const [askable, setAskable] = useState(false);
  const [asking, setAsking] = useState(false);
  const [outcome, setOutcome] = useState<PopupPermissionState | null>(null);

  useEffect(() => {
    if (!pending) return undefined;
    let active = true;
    void readInteractionPopupPermission(runtime.mode)
      // A browser that was asked before answers "granted" or "denied"; only an
      // unasked browser, or an app without a granted permission, is asked here.
      .then((permission) => { if (active) setAskable(runtime.mode === "web-browser" ? permission === "prompt" : permission !== "granted"); })
      .catch(() => { if (active) setAskable(false); });
    return () => { active = false; };
  }, [pending, runtime.mode]);

  async function enable() {
    setAsking(true);
    try {
      const permission = await requestInteractionPopupPermission(runtime.mode);
      // A grant needs no words except on macOS, where the system can still silence it.
      setOutcome(permission === "granted" && !isMacOSDevice() ? null : permission);
    } catch {
      setOutcome("unavailable");
    } finally {
      setAsking(false);
      answerNotificationFirstAsk("enabled");
    }
  }

  if (asking || outcome !== null) {
    const line = asking ? t("app.notificationFirstAsk.awaitingChoice")
      : outcome === "granted" ? t("app.notificationFirstAsk.grantedMacOS")
      : runtime.mode === "web-browser" ? t("app.notificationFirstAsk.siteSettings")
      : outcome === "unavailable" ? t("settings.notificationCapability.unavailable")
      : t(`settings.notificationCapability.recovery.${interactionPopupRecoveryGuide(runtime.mode)}`);
    return <Row align="center" gap="tight-normal" justify="center" wrap="wrap" className="notification-first-ask" role="status">
      <p>{line}</p>
      {asking ? null : <Button aria-label={t("app.notificationFirstAsk.close")} onClick={() => setOutcome(null)} variant="icon"><X aria-hidden="true" size={14} /></Button>}
    </Row>;
  }
  if (!pending || !askable) return null;
  return <Row align="center" gap="tight-normal" justify="center" wrap="wrap" className="notification-first-ask" role="region" aria-label={t("app.notificationFirstAsk.label")}>
    <p>{t("app.notificationFirstAsk.question")}</p>
    <Row gap="tight" className="notification-first-ask-actions">
      <Button onClick={() => { void enable(); }} size="sm" variant="primary">{t("app.notificationFirstAsk.enable")}</Button>
      <Button onClick={() => answerNotificationFirstAsk("declined")} size="sm" variant="ghost">{t("app.notificationFirstAsk.decline")}</Button>
    </Row>
  </Row>;
}
