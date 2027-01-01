import type { DashboardAttentionViewOutput, DashboardContextAlertViewOutput } from "@/generated/ui/schemas";
import { approvalTitle } from "@/infra/i18n/systemLabels";
import { t } from "@/infra/i18n/t";
import { plainMessagePreview } from "@/primitives/MarkdownBlock";

/** What one alert says: the Message, or that sending it failed or was never confirmed. */
export const alertText = (alert: DashboardContextAlertViewOutput, paths?: ReadonlyMap<string, string>) => {
  const excerpt = plainMessagePreview(alert.excerpt, paths);
  if (!alert.delivery_failed) return excerpt;
  return t(alert.possibly_delivered ? "personal.briefing.sendUnconfirmed" : "personal.briefing.sendFailed", { excerpt });
};

/** One Message that needs the person: a pending interaction request or an unread alert. */
export type InteractionArrival = Readonly<{
  connectionId: string;
  contextId: string;
  contextTitle: string;
  messageId: string;
  channelId: string;
  body: string;
}>;

/** Everything in one attention read that notifies the person, requests and alerts alike. */
export function attentionArrivals(connectionId: string, attention: DashboardAttentionViewOutput): InteractionArrival[] {
  const contextTitle = (contextId: string) => {
    const source = attention.sources.find((item) => item.context_id === contextId);
    return source?.title ?? contextId;
  };
  return [
    ...attention.pending_requests.map((request) => ({ connectionId, contextId: request.context_id, channelId: request.channel_id, messageId: request.message_id, contextTitle: contextTitle(request.context_id), body: `${request.description}\n${approvalTitle(request.title, request.permissions)}` })),
    ...attention.alerts.map((alert) => ({ connectionId, contextId: alert.context_id, channelId: alert.channel_id, messageId: alert.message_id, contextTitle: contextTitle(alert.context_id), body: alertText(alert) })),
  ];
}

export type InteractionNotificationSettings = Readonly<{
  popupEnabled: boolean;
  soundEnabled: boolean;
}>;

export type NotificationConversation = Pick<InteractionArrival, "connectionId" | "contextId" | "channelId">;

export type InteractionPopupPort = Readonly<{
  /** Resolves true when the notification itself carries the requested sound. */
  send: (title: string, body: string, withSound: boolean, conversation?: NotificationConversation) => Promise<boolean>;
}>;

export type InteractionSoundPort = Readonly<{
  play: () => Promise<void>;
  dispose: () => Promise<void>;
}>;

export type InteractionNotificationEffect = "popup" | "sound";

export type InteractionPopupUnavailableState = "prompt" | "denied" | "unavailable";

export class InteractionPopupUnavailableError extends Error {
  constructor(readonly permission: InteractionPopupUnavailableState) {
    super(`Popup notifications are unavailable on this device; permission=${permission}`);
    this.name = "InteractionPopupUnavailableError";
  }
}

export class InteractionNotificationCoordinator {
  private active = new Set<string>();
  private readonly settled = new Set<string>();
  private readonly settledOrder: string[] = [];
  private readonly pending = new Map<string, InteractionArrival>();

  constructor(
    private readonly popup: InteractionPopupPort,
    private readonly sound: InteractionSoundPort,
    private readonly reportFailure: (
      effect: InteractionNotificationEffect,
      failure: unknown,
    ) => void,
    private readonly capacity = 256,
  ) {
    if (!Number.isInteger(capacity) || capacity < 1) {
      throw new Error(
        `InteractionNotificationCoordinator: capacity must be a positive integer; capacity=${capacity}`,
      );
    }
  }

  /** Reconciles one canonical pending set; unknown preferences retain arrivals. */
  async reconcile(
    arrivals: readonly InteractionArrival[],
    settings: InteractionNotificationSettings | null,
  ): Promise<void> {
    const current = new Map(arrivals.map((arrival) => [
      `${arrival.connectionId}\u0000${arrival.contextId}\u0000${arrival.messageId}`, arrival,
    ]));
    for (const identity of this.active) {
      if (!current.has(identity)) {
        this.pending.delete(identity);
        this.rememberSettled(identity);
      }
    }
    for (const [identity, arrival] of current) {
      if (!this.active.has(identity) && !this.settled.has(identity)) this.pending.set(identity, arrival);
    }
    this.active = new Set(current.keys());
    if (settings === null) return;
    const queued = [...this.pending.values()];
    this.pending.clear();
    const unavailable = await Promise.all(queued.map((arrival) => this.applyEffects(arrival, settings)));
    // One notice per batch of arrivals, so a person who dismissed it hears of the next one.
    const first = unavailable.find((failure) => failure !== null);
    if (first !== undefined && first !== null) this.reportFailure("popup", first);
  }

  private async applyEffects(
    arrival: InteractionArrival,
    settings: InteractionNotificationSettings,
  ): Promise<InteractionPopupUnavailableError | null> {
    let soundCarried = false;
    let unavailable: InteractionPopupUnavailableError | null = null;
    if (settings.popupEnabled) {
      try {
        soundCarried = await this.popup.send(arrival.contextTitle, arrival.body, settings.soundEnabled, { connectionId: arrival.connectionId, contextId: arrival.contextId, channelId: arrival.channelId });
      } catch (failure: unknown) {
        if (failure instanceof InteractionPopupUnavailableError) unavailable = failure;
        else this.reportFailure("popup", failure);
      }
    }
    if (settings.soundEnabled && !soundCarried) {
      await this.sound.play().catch((failure: unknown) => {
        this.reportFailure("sound", failure);
      });
    }
    return unavailable;
  }

  private rememberSettled(identity: string): void {
    if (this.settled.has(identity)) return;
    this.settled.add(identity);
    this.settledOrder.push(identity);
    if (this.settledOrder.length <= this.capacity) {
      return;
    }
    const expired = this.settledOrder.shift();
    if (expired === undefined) {
      throw new Error(
        "InteractionNotificationCoordinator: settled order exceeded capacity without an oldest identity",
      );
    }
    this.settled.delete(expired);
  }
}
