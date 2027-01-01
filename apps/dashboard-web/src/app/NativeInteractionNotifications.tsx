import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { ApiClient } from "@/infra/platform/apiClient";
import { useContextAttentionQuery, useContextDirectoryQuery } from "@/domains/personal/contextQueries";
import { notificationFirstAskEnabled, requestNotificationFirstAsk } from "./notificationFirstAsk";
import { NotificationFirstAskBanner } from "./NotificationFirstAskBanner";
import { scopedSettingsDocumentQueryOptions } from "@/infra/query/scopedSettingsDocumentQuery";
import { queryKeys } from "@/infra/query/keys";
import { attentionArrivals, InteractionNotificationCoordinator, InteractionPopupUnavailableError, type InteractionSoundPort, type NotificationConversation } from "@/infra/notifications/interactionNotifications";
import { createInteractionPopupPort, createInteractionSoundPort, listenForNativeNotificationConversation } from "@/infra/notifications/platformInteractionNotifications";
import { useNoticeStore } from "./noticeStore";
import { t } from "@/infra/i18n/t";
import { useAppServices } from "./providers";
import { useWorkspaceNavigation } from "./useWorkspaceNavigation";
import { useClientConnectionState } from "./clientConnectionState";

const RUNNING_PHASES: ReadonlySet<string> = new Set(["queued", "running", "pausing", "cancelling"]);

export function NativeInteractionNotificationConnections() {
  const { connectionBook } = useClientConnectionState();
  const { clientFor, runtime } = useAppServices();
  const { openContext } = useWorkspaceNavigation();
  const openConversation = useCallback(({ connectionId, contextId, channelId }: NotificationConversation) => {
    openContext({ connectionId, contextId, inferenceId: null }, "conversation", { kind: "channel", channelId, preferLatest: true });
  }, [openContext]);
  const { pushFailureNotice } = useNoticeStore();
  useEffect(() => {
    if (runtime.mode !== "desktop-app" && runtime.mode !== "mobile-app") return;
    let disposed = false;
    const listener = listenForNativeNotificationConversation(runtime.mode, (conversation) => {
      if (!disposed) openConversation(conversation);
    });
    void listener.catch((failure: unknown) => {
      if (!disposed) pushFailureNotice(t("personal.decisions"), failure);
    });
    return () => {
      disposed = true;
      void listener.then((subscription) => subscription.unregister()).catch(() => undefined);
    };
  }, [openConversation, pushFailureNotice, runtime.mode]);
  return <>
    {connectionBook.entries.map((connection) => <NativeInteractionNotifications key={connection.id} connectionId={connection.id} api={clientFor(connection.apiBaseUrl)} openConversation={openConversation} />)}
    <NotificationFirstAskBanner />
  </>;
}

/** Pending requests and preferences remain canonical query data, not stream state. */
export function NativeInteractionNotifications({ api, connectionId, openConversation }: { api: ApiClient; connectionId: string; openConversation?: (conversation: NotificationConversation) => void }) {
  const attention = useContextAttentionQuery(api, connectionId);
  const settings = useQuery(scopedSettingsDocumentQueryOptions(api, connectionId, { scope: "instance" }));
  const directory = useContextDirectoryQuery(api, connectionId);
  const client = useQueryClient();
  const { pushFailureNotice, pushNotice } = useNoticeStore();
  const { runtime } = useAppServices();
  const sound = useRef<InteractionSoundPort | null>(null);
  const open = useRef(openConversation);
  open.current = openConversation;
  const [coordinator] = useState(() => new InteractionNotificationCoordinator(createInteractionPopupPort(runtime.mode, (conversation) => open.current?.(conversation)), {
    play: async () => { await sound.current?.play(); },
    dispose: async () => { await sound.current?.dispose(); },
  }, (_effect, failure) => {
    // A permission not yet asked is the first ask's to raise, and a declined one is never raised again.
    if (failure instanceof InteractionPopupUnavailableError && failure.permission === "prompt" && !notificationFirstAskEnabled()) return;
    if (failure instanceof InteractionPopupUnavailableError) pushNotice(t(`settings.notificationPermission.arrival.${failure.permission}`));
    else pushFailureNotice(t("personal.decisions"), failure);
  }));
  useEffect(() => {
    const ownedSound = createInteractionSoundPort();
    sound.current = ownedSound;
    return () => {
      sound.current = null;
      void ownedSound.dispose().catch((failure: unknown) => pushFailureNotice(t("personal.decisions"), failure));
    };
  }, [connectionId, pushFailureNotice]);
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState === "visible") void client.invalidateQueries({ queryKey: queryKeys.contextAttention(connectionId) });
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [client, connectionId]);
  // The first ask for system notifications waits for a purpose: a request that
  // needs the person, or a job left running while the page is hidden.
  const popupOn = settings.data?.fields.find((field) => field.key === "notifications.interaction_popup_enabled")?.effective_value === true;
  const needsYou = (attention.data?.pending_requests.length ?? 0) + (attention.data?.alerts.length ?? 0) > 0;
  const running = (directory.data?.items ?? []).some((item) => item.latest_inference != null && RUNNING_PHASES.has(item.latest_inference.phase));
  useEffect(() => {
    if (popupOn && needsYou) requestNotificationFirstAsk();
  }, [popupOn, needsYou]);
  useEffect(() => {
    if (!popupOn || !running) return undefined;
    const onHidden = () => { if (document.visibilityState === "hidden") requestNotificationFirstAsk(); };
    document.addEventListener("visibilitychange", onHidden);
    return () => document.removeEventListener("visibilitychange", onHidden);
  }, [popupOn, running]);
  useEffect(() => {
    const popup = settings.data?.fields.find((field) => field.key === "notifications.interaction_popup_enabled")?.effective_value;
    const sound = settings.data?.fields.find((field) => field.key === "notifications.interaction_sound_enabled")?.effective_value;
    const preferences = typeof popup === "boolean" && typeof sound === "boolean" ? { popupEnabled: popup, soundEnabled: sound } : null;
    if (attention.data === undefined) return;
    void coordinator.reconcile(attentionArrivals(connectionId, attention.data), preferences);
  }, [attention.data, settings.data, connectionId, coordinator]);
  return null;
}
