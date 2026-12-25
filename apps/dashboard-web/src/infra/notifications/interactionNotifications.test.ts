import { describe, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { attentionArrivals, InteractionNotificationCoordinator, InteractionPopupUnavailableError } from "./interactionNotifications";

const ARRIVAL = {
  connectionId: "local",
  contextId: "context-1",
  contextTitle: "Release automation",
  messageId: "interaction-1",
  channelId: "channel-1",
  body: "Publish package\nApprove publication",
} as const;

describe("interaction notification coordinator", () => {
  it("delivers exact Context, request, and interaction title once", async () => {
    const popup = vi.fn(async () => false);
    const sound = vi.fn(async () => undefined);
    const coordinator = new InteractionNotificationCoordinator(
      { send: popup },
      { play: sound, dispose: async () => undefined },
      vi.fn(),
    );

    await coordinator.reconcile([ARRIVAL], { popupEnabled: true, soundEnabled: true });
    await coordinator.reconcile([ARRIVAL], { popupEnabled: true, soundEnabled: true });

    expect(popup).toHaveBeenCalledTimes(1);
    expect(popup).toHaveBeenCalledWith(
      "Release automation",
      "Publish package\nApprove publication",
      true,
      { connectionId: ARRIVAL.connectionId, contextId: ARRIVAL.contextId, channelId: ARRIVAL.channelId },
    );
    expect(sound).toHaveBeenCalledTimes(1);
  });

  it("isolates popup and sound failure and obeys independent switches", async () => {
    const report = vi.fn();
    const coordinator = new InteractionNotificationCoordinator(
      { send: async () => { throw new Error("popup failed"); } },
      { play: async () => { throw new Error("sound failed"); }, dispose: async () => undefined },
      report,
    );

    await coordinator.reconcile([ARRIVAL], { popupEnabled: true, soundEnabled: false });

    expect(report).toHaveBeenCalledTimes(1);
    expect(report.mock.calls[0]?.[0]).toBe("popup");
  });

  it("reports ordinary popup delivery failures during an unavailable capability episode", async () => {
    const unavailable = new InteractionPopupUnavailableError("denied");
    const failure = new Error("Notification service failed");
    let currentFailure: Error = unavailable;
    const report = vi.fn();
    const coordinator = new InteractionNotificationCoordinator(
      { send: async () => { throw currentFailure; } },
      { play: async () => undefined, dispose: async () => undefined },
      report,
    );
    const settings = { popupEnabled: true, soundEnabled: false };
    await coordinator.reconcile([ARRIVAL], settings);
    currentFailure = failure;
    await coordinator.reconcile([ARRIVAL, { ...ARRIVAL, messageId: "interaction-2" }, { ...ARRIVAL, messageId: "interaction-3" }], settings);
    expect(report.mock.calls).toEqual([["popup", unavailable], ["popup", failure], ["popup", failure]]);
  });

  it("plays no second sound when the notification carries it, and plays one otherwise", async () => {
    const sound = vi.fn(async () => undefined);
    const carried = new InteractionNotificationCoordinator({ send: async () => true }, { play: sound, dispose: async () => undefined }, vi.fn());
    await carried.reconcile([ARRIVAL], { popupEnabled: true, soundEnabled: true });
    expect(sound).toHaveBeenCalledTimes(0);
    const popupOff = new InteractionNotificationCoordinator({ send: async () => true }, { play: sound, dispose: async () => undefined }, vi.fn());
    await popupOff.reconcile([ARRIVAL], { popupEnabled: false, soundEnabled: true });
    expect(sound).toHaveBeenCalledTimes(1);
    const refused = new InteractionNotificationCoordinator({ send: async () => { throw new InteractionPopupUnavailableError("denied"); } }, { play: sound, dispose: async () => undefined }, vi.fn());
    await refused.reconcile([ARRIVAL], { popupEnabled: true, soundEnabled: true });
    expect(sound).toHaveBeenCalledTimes(2);
  });

  it("reports an unavailable permission once per batch of arrivals, not once for the tab", async () => {
    const report = vi.fn();
    const coordinator = new InteractionNotificationCoordinator(
      { send: async () => { throw new InteractionPopupUnavailableError("prompt"); } },
      { play: async () => undefined, dispose: async () => undefined },
      report,
    );
    const settings = { popupEnabled: true, soundEnabled: false };
    const other = { ...ARRIVAL, messageId: "interaction-2" };
    await coordinator.reconcile([ARRIVAL, other], settings);
    expect(report).toHaveBeenCalledTimes(1);
    await coordinator.reconcile([ARRIVAL, other, { ...ARRIVAL, messageId: "interaction-3" }], settings);
    expect(report).toHaveBeenCalledTimes(2);
  });

  it("keeps equal opaque Message identities in different Contexts distinct", async () => {
    const popup = vi.fn(async () => false);
    const coordinator = new InteractionNotificationCoordinator({ send: popup }, { play: async () => undefined, dispose: async () => undefined }, vi.fn());
    const settings = { popupEnabled: true, soundEnabled: false };
    await coordinator.reconcile([ARRIVAL], settings);
    await coordinator.reconcile([ARRIVAL, { ...ARRIVAL, contextId: "other-context" }], settings);
    expect(popup).toHaveBeenCalledTimes(2);
  });

  it("queues an arrival whose preferences are still unresolved and delivers it once resolved", async () => {
    const popup = vi.fn(async () => false);
    const sound = vi.fn(async () => undefined);
    const coordinator = new InteractionNotificationCoordinator(
      { send: popup },
      { play: sound, dispose: async () => undefined },
      vi.fn(),
    );

    await coordinator.reconcile([ARRIVAL], null);
    expect(popup).not.toHaveBeenCalled();
    expect(sound).not.toHaveBeenCalled();

    await coordinator.reconcile([ARRIVAL], { popupEnabled: true, soundEnabled: true });

    expect(popup).toHaveBeenCalledTimes(1);
    expect(sound).toHaveBeenCalledTimes(1);
  });

  it("does not re-queue or re-deliver an arrival retried while preferences are still unresolved", async () => {
    const popup = vi.fn(async () => false);
    const sound = vi.fn(async () => undefined);
    const coordinator = new InteractionNotificationCoordinator(
      { send: popup },
      { play: sound, dispose: async () => undefined },
      vi.fn(),
    );

    await coordinator.reconcile([ARRIVAL], null);
    await coordinator.reconcile([ARRIVAL], null);
    await coordinator.reconcile([ARRIVAL], { popupEnabled: true, soundEnabled: true });

    expect(popup).toHaveBeenCalledTimes(1);
    expect(sound).toHaveBeenCalledTimes(1);
  });

  it("retains every pending identity beyond settled-history capacity and drops settled unresolved arrivals", async () => {
    const popup = vi.fn(async () => false);
    const coordinator = new InteractionNotificationCoordinator({ send: popup }, { play: async () => undefined, dispose: async () => undefined }, vi.fn(), 1);
    const other = { ...ARRIVAL, messageId: "interaction-2" };
    await coordinator.reconcile([ARRIVAL, other], null);
    await coordinator.reconcile([ARRIVAL, other], { popupEnabled: true, soundEnabled: false });
    await coordinator.reconcile([ARRIVAL, other], { popupEnabled: true, soundEnabled: false });
    expect(popup).toHaveBeenCalledTimes(2);
    const pending = { ...ARRIVAL, messageId: "unresolved" };
    await coordinator.reconcile([ARRIVAL, other, pending], null);
    await coordinator.reconcile([ARRIVAL, other], { popupEnabled: true, soundEnabled: false });
    expect(popup).toHaveBeenCalledTimes(2);
  });

  it("deduplicates an overlapping refresh before its popup resolves", async () => {
    let finish: (() => void) | undefined;
    const popup = vi.fn(() => new Promise<boolean>((resolve) => { finish = () => resolve(false); }));
    const coordinator = new InteractionNotificationCoordinator({ send: popup }, { play: async () => undefined, dispose: async () => undefined }, vi.fn());
    const first = coordinator.reconcile([ARRIVAL], { popupEnabled: true, soundEnabled: false });
    await coordinator.reconcile([ARRIVAL], { popupEnabled: true, soundEnabled: false });
    expect(popup).toHaveBeenCalledOnce();
    finish?.();
    await first;
  });
});

describe("attention arrivals", () => {
  it("states pending requests and unread alerts as one kind of arrival", () => {
    const source = { waits_only_for_reply: false, context_id: "context-1", parent_context_id: null, layer: "workspace", title: "Release automation", instructions: null, lifecycle: null, revision: null, availability: "available" } as const;
    const arrivals = attentionArrivals("local", {
      observed_at: 1, failed_inferences: [], submissions: [], sources: [source],
      pending_requests: [{ context_id: "context-1", channel_id: "channel-1", message_id: "interaction-1", title: "Approve publication", description: "Publish package", permissions: [], asked_at: 1 }],
      alerts: [{ context_id: "context-1", channel_id: "channel-1", message_id: "alert-1", excerpt: "Loss diverged", occurred_at: 2, delivery_failed: false, possibly_delivered: false }, { context_id: "unknown", channel_id: "channel-2", message_id: "alert-2", excerpt: "Price dropped", occurred_at: 3, delivery_failed: false, possibly_delivered: false }],
    });
    expect(arrivals).toEqual([
      ARRIVAL,
      { connectionId: "local", contextId: "context-1", contextTitle: "Release automation", channelId: "channel-1", messageId: "alert-1", body: "Loss diverged" },
      { connectionId: "local", contextId: "unknown", contextTitle: "unknown", channelId: "channel-2", messageId: "alert-2", body: "Price dropped" },
    ]);
  });

  it("states a failed send as a send failure, not as the Message", () => {
    const arrivals = attentionArrivals("local", {
      observed_at: 1, failed_inferences: [], submissions: [], sources: [], pending_requests: [],
      alerts: [{ context_id: "context-1", channel_id: "channel-1", message_id: "sent-1", excerpt: "Weekly report", occurred_at: 2, delivery_failed: true, possibly_delivered: false }],
    });
    expect(arrivals.map(arrival => arrival.body)).toEqual([t("personal.briefing.sendFailed", { excerpt: "Weekly report" })]);
  });

  it("states a send nobody confirmed as unconfirmed, not as a failure", () => {
    const arrivals = attentionArrivals("local", {
      observed_at: 1, failed_inferences: [], submissions: [], sources: [], pending_requests: [],
      alerts: [{ context_id: "context-1", channel_id: "channel-1", message_id: "sent-1", excerpt: "You can chat here now.", occurred_at: 2, delivery_failed: true, possibly_delivered: true }],
    });
    expect(arrivals.map(arrival => arrival.body)).toEqual([t("personal.briefing.sendUnconfirmed", { excerpt: "You can chat here now." })]);
  });
});
