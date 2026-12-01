import { t } from "@/infra/i18n/t";
import type { ClientHostKind } from "@/app/env";
import interactionSound from "./sounds/interaction.mp3?inline";
import {
  isPermissionGranted,
  requestPermission,
  sendNotification,
  onAction,
  registerActionTypes,
} from "@tauri-apps/plugin-notification";
import {
  InteractionPopupUnavailableError,
  type InteractionPopupUnavailableState,
  type InteractionPopupPort,
  type InteractionSoundPort,
  type NotificationConversation,
} from "./interactionNotifications";

export type PopupPermissionState = "granted" | InteractionPopupUnavailableState;

export function interactionPopupRecoveryGuide(host: ClientHostKind) {
  const { platform = "", userAgent = "", maxTouchPoints = 0 } = globalThis.navigator ?? {};
  if (host === "web-browser") {
    return /Safari/.test(userAgent) && !/Chrome|Chromium|Edg|Android/.test(userAgent) ? "safari" : "browser";
  }
  if (/Android/.test(userAgent)) return "android";
  if (/iPhone|iPad|iPod/.test(userAgent) || (/Mac/.test(platform) && maxTouchPoints > 1)) return "ios";
  if (/Mac/.test(platform)) return "macos";
  return "native";
}

/** A Mac, where the system's own notification settings can silence an allowed browser or app. */
export function isMacOSDevice(): boolean {
  const { platform = "", maxTouchPoints = 0 } = globalThis.navigator ?? {};
  return /Mac/.test(platform) && maxTouchPoints <= 1;
}

export async function readInteractionPopupPermission(
  host: ClientHostKind,
): Promise<PopupPermissionState> {
  if (host === "desktop-app" || host === "mobile-app") {
    return (await isPermissionGranted()) ? "granted" : "denied";
  }
  if (!("Notification" in globalThis)) {
    return "unavailable";
  }
  if (globalThis.Notification.permission === "granted") {
    return "granted";
  }
  return globalThis.Notification.permission === "denied" ? "denied" : "prompt";
}

export type NotificationSettingsOpen = {
  outcome: "opened" | "unsupported" | "failed";
};

const OPEN_APP_NOTIFICATION_SETTINGS = "open_app_notification_settings";

function notificationSettingsOutcome(value: unknown): NotificationSettingsOpen["outcome"] | null {
  if (typeof value !== "object" || value === null || !("outcome" in value)) return null;
  const outcome = value.outcome;
  return outcome === "opened" || outcome === "unsupported" || outcome === "failed" ? outcome : null;
}

/** Discover the packaged shell's capability without guessing from a browser platform string. */
export async function readInteractionNotificationSettingsAvailability(host: ClientHostKind): Promise<boolean> {
  if (host !== "desktop-app") return false;
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    return await invoke<unknown>("notification_settings_available") === true;
  } catch {
    return false;
  }
}

/** Open the fixed native Notifications pane; never accept a caller URL or app identity. */
export async function openInteractionNotificationSettings(
  host: ClientHostKind,
): Promise<NotificationSettingsOpen> {
  if (host !== "desktop-app") {
    return { outcome: "unsupported" };
  }
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    const outcome = notificationSettingsOutcome(await invoke(OPEN_APP_NOTIFICATION_SETTINGS));
    return { outcome: outcome ?? "failed" };
  } catch {
    return { outcome: "failed" };
  }
}

export async function requestInteractionPopupPermission(
  host: ClientHostKind,
): Promise<PopupPermissionState> {
  if (host === "desktop-app" || host === "mobile-app") {
    if (await isPermissionGranted()) {
      return "granted";
    }
    return (await requestPermission()) === "granted"
      ? "granted"
      : "denied";
  }
  if (!("Notification" in globalThis)) {
    return "unavailable";
  }
  if (globalThis.Notification.permission === "granted") {
    return "granted";
  }
  if (globalThis.Notification.permission === "denied") return "denied";
  const permission = await globalThis.Notification.requestPermission();
  return permission === "default" ? "prompt" : permission;
}

/** The sound option of a desktop native notification, or null where the platform has none. */
function nativeNotificationSound(host: ClientHostKind): Readonly<{ sound?: string }> | null {
  if (host !== "desktop-app") return null;
  const guide = interactionPopupRecoveryGuide(host);
  if (guide === "macos") return { sound: "Ping" };
  if (guide !== "native") return null;
  const { platform = "" } = globalThis.navigator ?? {};
  // A Windows toast plays the system's default sound unless told otherwise.
  if (/Win/.test(platform)) return {};
  return /Linux/.test(platform) ? { sound: "message-new-instant" } : null;
}

const CONVERSATION_ACTION = "open-conversation";

export async function listenForNativeNotificationConversation(host: ClientHostKind, open: (conversation: NotificationConversation) => void) {
  if (host === "mobile-app") {
    await registerActionTypes([{ id: CONVERSATION_ACTION, actions: [{ id: CONVERSATION_ACTION, title: t("personal.views.conversation"), foreground: true }] }]);
  }
  return onAction(({ actionId, notification }) => {
    if (actionId !== "tap" && actionId !== CONVERSATION_ACTION) return;
    const { connectionId, contextId, channelId } = notification?.extra ?? {};
    if (typeof connectionId === "string" && connectionId &&
        typeof contextId === "string" && contextId &&
        typeof channelId === "string" && channelId) {
      open({ connectionId, contextId, channelId });
    }
  });
}

export function createInteractionPopupPort(
  host: ClientHostKind,
  open?: (conversation: NotificationConversation) => void,
): InteractionPopupPort {
  return {
    send: async (title, body, withSound, conversation) => {
      const permission = await readInteractionPopupPermission(host);
      if (permission !== "granted") {
        throw new InteractionPopupUnavailableError(permission);
      }
      if (host === "desktop-app" || host === "mobile-app") {
        const nativeSound = withSound ? nativeNotificationSound(host) : null;
        const actionTypeId = host === "mobile-app" && open !== undefined && conversation !== undefined ? CONVERSATION_ACTION : undefined;
        sendNotification({ title, body, ...nativeSound, ...(conversation === undefined ? {} : { extra: conversation }), ...(actionTypeId === undefined ? {} : { actionTypeId }) });
        return nativeSound !== null;
      }
      const notification = new globalThis.Notification(title, { body });
      if (open !== undefined && conversation !== undefined) {
        notification.onclick = () => {
          window.focus();
          open(conversation);
          notification.close();
        };
      }
      return false;
    },
  };
}

const INTERACTION_SOUND_GAIN = 0.35;

function interactionSoundBytes(): ArrayBuffer {
  const encoded = atob(interactionSound.slice(interactionSound.indexOf(",") + 1));
  return Uint8Array.from(encoded, (character) => character.charCodeAt(0)).buffer;
}

function audioContextConstructor(): typeof AudioContext {
  const constructor = globalThis.AudioContext;
  if (constructor === undefined) {
    throw new Error(
      "createInteractionSoundPort.play: Web Audio API is unavailable",
    );
  }
  return constructor;
}

export function createInteractionSoundPort(): InteractionSoundPort {
  let context: AudioContext | null = null;
  let disposed = false;
  let disposal: Promise<void> | null = null;
  let decoded: Promise<AudioBuffer> | null = null;

  function acquireContext(): AudioContext {
    if (context === null) {
      context = new (audioContextConstructor())();
    }
    return context;
  }

  function removeGestureListeners(): void {
    globalThis.removeEventListener?.("pointerdown", unlockOnGesture, true);
    globalThis.removeEventListener?.("keydown", unlockOnGesture, true);
  }

  // Async arrivals cannot unlock Web Audio. A failed gesture unlock is
  // reported by play(), where the notification owner can surface the failure.
  async function unlockOnGesture(): Promise<void> {
    removeGestureListeners();
    if (disposed) return;
    try {
      await acquireContext().resume();
    } catch {
      // Playback retains the observable capability check.
    }
  }
  if ("addEventListener" in globalThis) {
    globalThis.addEventListener("pointerdown", unlockOnGesture, {
      capture: true,
      once: true,
    });
    globalThis.addEventListener("keydown", unlockOnGesture, {
      capture: true,
      once: true,
    });
  }

  return {
    play: async () => {
      if (disposed) return;
      const activeContext = acquireContext();
      if (activeContext.state === "suspended") {
        try {
          await activeContext.resume();
        } catch (failure: unknown) {
          if (disposed) return;
          throw failure;
        }
      }
      if (disposed) return;
      if (activeContext.state !== "running") {
        throw new Error(
          `createInteractionSoundPort.play: AudioContext did not reach the running state; state=${activeContext.state}. Web Audio must be unlocked during a user gesture (click, keypress) before it can play audio.`,
        );
      }
      decoded ??= activeContext.decodeAudioData(interactionSoundBytes());
      const buffer = await decoded;
      if (disposed) return;
      const source = activeContext.createBufferSource();
      const gain = activeContext.createGain();
      gain.gain.value = INTERACTION_SOUND_GAIN;
      source.buffer = buffer;
      source.connect(gain);
      gain.connect(activeContext.destination);
      source.start();
    },
    dispose: () => {
      if (disposal !== null) return disposal;
      disposed = true;
      removeGestureListeners();
      disposal = context === null || context.state === "closed"
        ? Promise.resolve()
        : context.close();
      return disposal;
    },
  };
}
