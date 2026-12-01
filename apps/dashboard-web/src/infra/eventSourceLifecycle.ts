import { z } from "zod";
import { getDashboardEventsStreamUrl } from "@/generated/ui/client";
import { DashboardEventSubscription, DashboardEventTransportFrame } from "@/generated/ui/schemas";
import { IMSetupSessionState } from "@/generated/ui/schemas/iMSetupSessionState.zod";
import type { ApiClient } from "./platform/apiClient";
import { ApiError } from "./platform/apiError";

export type ManagedEventSource = { readonly close: () => void };
type EventSourceLifecycleOptions = {
  readonly api: ApiClient;
  readonly url: string;
  readonly eventNames: readonly string[];
  readonly onMessage: (event: MessageEvent<string>) => boolean;
  readonly onOpen?: () => void;
  readonly onError?: (opened: boolean) => void;
  readonly reconnectOnError?: boolean;
};
type Subscriber = EventSourceLifecycleOptions;

const wireSchema = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("hello") }),
  z.object({ kind: z.literal("snapshot"), peer: z.string(), subscriptions: z.array(DashboardEventSubscription) }),
  z.object({ kind: z.literal("open"), url: z.string(), peer: z.string().optional() }),
  z.object({ kind: z.literal("message"), url: z.string(), eventName: z.string(), data: z.string(), lastEventId: z.string() }),
  z.object({ kind: z.literal("error"), url: z.string(), terminal: z.boolean() }),
  z.object({ kind: z.literal("end"), url: z.string() }),
  z.object({ kind: z.literal("state"), phase: z.enum(["live", "reconnecting", "stopped"]), status: z.number().nullable() }),
]);
type Subscription = z.output<typeof DashboardEventSubscription>;
type Wire = z.infer<typeof wireSchema>;
type Frame = Exclude<Wire, { kind: "hello" | "snapshot" | "state" }>;

/**
 * Whether this browser's live connection to one Host is up. `reconnecting`
 * retries on its own; `stopped` is a refusal that stands until
 * `reconnectLiveStreams` asks again, and names the HTTP status that refused.
 */
export type LiveStreamState = Readonly<{ phase: "live" | "reconnecting" | "stopped"; status: number | null }>;
const LIVE: LiveStreamState = { phase: "live", status: null };
/** No frame for this long means the transport died without saying so, as after a sleep. */
export const LIVE_STREAM_SILENCE_MS = 45_000;

type BrowserShare = {
  readonly api: ApiClient;
  readonly peer: string;
  readonly channel: BroadcastChannel;
  readonly lifetime: AbortController;
  readonly locals: Map<string, Set<Subscriber>>;
  readonly peers: Map<string, readonly Subscription[]>;
  readonly watching: Set<string>;
  readonly cursors: Map<string, string>;
  readonly opened: Set<string>;
  releasePeer: () => void;
  leading: boolean;
  released: boolean;
  revision: number;
  retryMilliseconds: number;
  failures: number;
  wakeRetry: (() => void) | null;
  fetchAbort: AbortController | null;
  state: LiveStreamState;
};
const shares = new Map<string, BrowserShare>();
const stateListeners = new Map<string, Set<() => void>>();

function setState(share: BrowserShare, state: LiveStreamState, announce: boolean): void {
  if (share.state.phase === state.phase && share.state.status === state.status) return;
  share.state = state;
  if (announce && !share.released) share.channel.postMessage({ kind: "state", ...state } satisfies Wire);
  for (const listener of stateListeners.get(share.api.rootUrl()) ?? []) listener();
}

/** The live connection's state for one Host; live while nothing subscribes. */
export function liveStreamState(api: ApiClient): LiveStreamState {
  return shares.get(api.rootUrl())?.state ?? LIVE;
}

export function subscribeLiveStreamState(api: ApiClient, listener: () => void): () => void {
  const root = api.rootUrl();
  const listeners = stateListeners.get(root) ?? new Set<() => void>();
  listeners.add(listener);
  stateListeners.set(root, listeners);
  return () => { listeners.delete(listener); if (listeners.size === 0) stateListeners.delete(root); };
}

/** Ask a stopped connection again, keeping every view's subscription. */
export function reconnectLiveStreams(api: ApiClient): void {
  const share = shares.get(api.rootUrl());
  if (share === undefined || share.released || share.state.phase !== "stopped") return;
  setState(share, { phase: "reconnecting", status: null }, true);
  share.failures = 0;
  if (share.leading) { share.wakeRetry?.(); return; }
  requestLead(share);
}
const terminalSetupStates = new Set<string>([
  IMSetupSessionState.enum.completed, IMSetupSessionState.enum.expired,
  IMSetupSessionState.enum.failed, IMSetupSessionState.enum.cancelled,
]);
export function isTerminalIMSetupSessionState(state: string): boolean { return terminalSetupStates.has(state); }

function subscriptions(share: BrowserShare): Subscription[] {
  const urls = new Set(share.locals.keys());
  for (const peer of share.peers.values()) for (const subscription of peer) urls.add(subscription.url);
  return Array.from(urls, (url) => ({ url, after_cursor: share.cursors.get(url) ?? "" }));
}
function membership(share: BrowserShare): string { return JSON.stringify(subscriptions(share).map((entry) => entry.url).sort()); }
function replaceMembership(share: BrowserShare, before: string): void {
  if (membership(share) === before) return;
  share.revision += 1;
  share.fetchAbort?.abort();
  share.wakeRetry?.();
  const active = new Set(subscriptions(share).map((entry) => entry.url));
  for (const url of share.cursors.keys()) if (!active.has(url)) { share.cursors.delete(url); share.opened.delete(url); }
}
function announce(share: BrowserShare): void {
  share.channel.postMessage({ kind: "snapshot", peer: share.peer,
    subscriptions: Array.from(share.locals.keys(), (url) => ({ url, after_cursor: share.cursors.get(url) ?? "" })),
  } satisfies Wire);
}
function release(share: BrowserShare): void {
  if (share.released || share.locals.size > 0) return;
  share.released = true;
  shares.delete(share.api.rootUrl());
  share.fetchAbort?.abort();
  share.wakeRetry?.();
  share.lifetime.abort();
  share.releasePeer();
  share.channel.close();
  for (const listener of stateListeners.get(share.api.rootUrl()) ?? []) listener();
}
function drop(share: BrowserShare, url: string, subscriber: Subscriber): void {
  if (share.released || !share.locals.get(url)?.has(subscriber)) return;
  const before = membership(share);
  const local = share.locals.get(url);
  local?.delete(subscriber);
  if (local?.size === 0) share.locals.delete(url);
  announce(share);
  replaceMembership(share, before);
  release(share);
}
function apply(share: BrowserShare, frame: Frame): void {
  if (frame.kind === "open" && frame.peer !== undefined && frame.peer !== share.peer) return;
  if (frame.kind === "open" || frame.kind === "message") setState(share, LIVE, false);
  if (frame.kind === "open") share.opened.add(frame.url);
  if (frame.kind === "message") share.cursors.set(frame.url, frame.lastEventId);
  const local = share.locals.get(frame.url);
  if (local === undefined) return;
  for (const subscriber of local) {
    if (frame.kind === "open") subscriber.onOpen?.();
    else if (frame.kind === "error") {
      subscriber.onError?.(share.opened.has(frame.url));
      if (frame.terminal || !subscriber.reconnectOnError) drop(share, frame.url, subscriber);
    } else if (frame.kind === "end") drop(share, frame.url, subscriber);
    else if (subscriber.eventNames.includes(frame.eventName)) {
      if (subscriber.onMessage(new MessageEvent<string>(frame.eventName, { data: frame.data, lastEventId: frame.lastEventId }))) drop(share, frame.url, subscriber);
    }
  }
}
function publish(share: BrowserShare, frame: Frame): void {
  if (share.released) return;
  share.channel.postMessage(frame);
  apply(share, frame);
}

/**
 * A Host that is starting, stopping or saturated answers 503 or 429 and will
 * serve the stream again; every other refusal stands.
 */
function refusalPasses(status: number): boolean {
  return status === 503 || status === 429;
}

/** A decoder belongs to one response; transport chunks never define SSE frames. */
function sseDecoder(onFrame: (name: string, data: string, id: string) => void, onRetry: (delay: number) => void): (chunk: string) => void {
  let buffer = "";
  let name = "message";
  let id = "";
  let data: string[] = [];
  return (chunk) => {
    buffer += chunk;
    let delimiter = /\r\n|\r|\n/.exec(buffer);
    while (delimiter !== null) {
      if (delimiter[0] === "\r" && delimiter.index === buffer.length - 1) break;
      const line = buffer.slice(0, delimiter.index);
      buffer = buffer.slice(delimiter.index + delimiter[0].length);
      if (line === "") {
        if (data.length > 0) onFrame(name, data.join("\n"), id);
        name = "message"; data = [];
      } else if (!line.startsWith(":")) {
        const colon = line.indexOf(":");
        const field = colon === -1 ? line : line.slice(0, colon);
        const raw = colon === -1 ? "" : line.slice(colon + 1);
        const value = raw.startsWith(" ") ? raw.slice(1) : raw;
        if (field === "data") data.push(value);
        else if (field === "event") name = value;
        else if (field === "id" && !value.includes("\0")) id = value;
        else if (field === "retry" && /^\d+$/.test(value)) onRetry(Math.min(60_000, Math.max(100, Number(value))));
      }
      delimiter = /\r\n|\r|\n/.exec(buffer);
    }
  };
}
async function connect(share: BrowserShare, requested: readonly Subscription[]): Promise<boolean> {
  const abort = new AbortController();
  share.fetchAbort = abort;
  const headers = new Headers({ Accept: "text/event-stream", "Content-Type": "application/json" });
  const resumed = requested.filter((entry) => entry.after_cursor !== "");
  if (resumed.length > 0) headers.set("Last-Event-ID", JSON.stringify(resumed[resumed.length - 1]));
  try {
    const response = await share.api.fetch(getDashboardEventsStreamUrl(), {
      method: "POST", headers, signal: abort.signal, cache: "no-store", body: JSON.stringify({ subscriptions: requested }),
    });
    if (response.status === 204) {
      for (const entry of requested) publish(share, { kind: "end", url: entry.url });
      return false;
    }
    if (!response.headers.get("Content-Type")?.startsWith("text/event-stream") || response.body === null) throw new Error("The backend did not return an event stream.");
    const decoders = new Map<string, (chunk: string) => void>();
    const decode = sseDecoder((_name, data) => {
      const frame = DashboardEventTransportFrame.parse(JSON.parse(data));
      // A passing refusal of one member reconnects the whole transport after the usual back-off.
      if (frame.status !== 200 && refusalPasses(frame.status)) { abort.abort(); return; }
      if (frame.status !== 200) { publish(share, { kind: "error", url: frame.url, terminal: true }); return; }
      if (frame.ended) { publish(share, { kind: "end", url: frame.url }); return; }
      if (frame.frame == null) { publish(share, { kind: "open", url: frame.url }); return; }
      let decoder = decoders.get(frame.url);
      if (decoder === undefined) {
        decoder = sseDecoder((eventName, payload, lastEventId) => {
          share.failures = 0;
          publish(share, { kind: "message", url: frame.url, eventName, data: payload, lastEventId });
        }, (delay) => { share.retryMilliseconds = delay; });
        decoders.set(frame.url, decoder);
      }
      decoder(frame.frame);
    }, (delay) => { share.retryMilliseconds = delay; });
    const reader = response.body.getReader();
    // Every member keeps its stream alive; silence past this means a dead transport.
    let silence: ReturnType<typeof setTimeout> | null = null;
    const listen = (): void => { if (silence !== null) clearTimeout(silence); silence = setTimeout(() => { abort.abort(); void reader.cancel().catch(() => undefined); }, LIVE_STREAM_SILENCE_MS); };
    try {
      const decoder = new TextDecoder();
      listen();
      while (!abort.signal.aborted) {
        const chunk = await reader.read();
        if (chunk.done) break;
        listen();
        decode(decoder.decode(chunk.value, { stream: true }));
      }
    } finally { if (silence !== null) clearTimeout(silence); await reader.cancel().catch(() => undefined); reader.releaseLock(); }
  } catch (failure: unknown) {
    if (abort.signal.aborted || share.released) return true;
    if (failure instanceof ApiError && !refusalPasses(failure.status)) {
      // A subscriber that reconnects on error stays for the person's reconnect; others end.
      for (const entry of requested) publishRefusal(share, entry.url);
      setState(share, { phase: "stopped", status: failure.status }, true);
      return false;
    }
  } finally { if (share.fetchAbort === abort) share.fetchAbort = null; }
  return true;
}
function publishRefusal(share: BrowserShare, url: string): void {
  share.channel.postMessage({ kind: "error", url, terminal: false } satisfies Wire);
  for (const subscriber of Array.from(share.locals.get(url) ?? [])) {
    subscriber.onError?.(share.opened.has(url));
    if (!subscriber.reconnectOnError) drop(share, url, subscriber);
  }
}
function requestLead(share: BrowserShare): void {
  void navigator.locks.request(`perdura-events:${share.api.rootUrl()}`, { signal: share.lifetime.signal }, () => lead(share)).catch((failure: unknown) => lockFailure(share, failure));
}
async function lead(share: BrowserShare): Promise<void> {
  share.leading = true;
  share.peers.clear();
  share.channel.postMessage({ kind: "hello" } satisfies Wire);
  try {
    while (!share.released) {
      const revision = share.revision;
      const requested = subscriptions(share);
      if (requested.length === 0 || !await connect(share, requested)) return;
      if (share.released) return;
      if (revision !== share.revision) continue;
      setState(share, { phase: "reconnecting", status: null }, true);
      for (const entry of requested) publish(share, { kind: "error", url: entry.url, terminal: false });
      if (share.released) return;
      await new Promise<void>((resolve) => {
        const timer = setTimeout(done, Math.min(30_000, share.retryMilliseconds * 2 ** Math.min(share.failures++, 5)));
        function done(): void { clearTimeout(timer); share.wakeRetry = null; resolve(); }
        share.wakeRetry = done;
      });
    }
  } finally { share.leading = false; }
}
function lockFailure(share: BrowserShare, failure: unknown): void {
  if (share.released || (failure instanceof DOMException && failure.name === "AbortError")) return;
  throw failure;
}
function watchPeer(share: BrowserShare, peer: string): void {
  if (!share.leading || share.watching.has(peer)) return;
  share.watching.add(peer);
  void navigator.locks.request(`perdura-events-peer:${peer}`, { signal: share.lifetime.signal }, () => {
    const before = membership(share);
    share.peers.delete(peer);
    share.watching.delete(peer);
    replaceMembership(share, before);
  }).catch((failure: unknown) => lockFailure(share, failure));
}
function start(api: ApiClient, url: string, subscriber: Subscriber, cursor: string): BrowserShare {
  const share: BrowserShare = {
    api, peer: crypto.randomUUID(), channel: new BroadcastChannel(`perdura-events:${api.rootUrl()}`),
    lifetime: new AbortController(), locals: new Map([[url, new Set([subscriber])]]), peers: new Map(), watching: new Set(),
    cursors: new Map([[url, cursor]]), opened: new Set(), releasePeer: () => undefined,
    leading: false, released: false, revision: 0, retryMilliseconds: 1000, failures: 0, wakeRetry: null, fetchAbort: null,
    state: LIVE,
  };
  // Back online, a waiting reconnect need not sit out its back-off.
  globalThis.addEventListener?.("online", () => share.wakeRetry?.(), { signal: share.lifetime.signal });
  share.channel.onmessage = (event: MessageEvent<unknown>) => {
    const parsed = wireSchema.safeParse(event.data);
    if (!parsed.success || share.released) return;
    const wire = parsed.data;
    if (wire.kind === "hello") { announce(share); return; }
    if (wire.kind === "state") { if (!share.leading) setState(share, { phase: wire.phase, status: wire.status }, false); return; }
    if (wire.kind === "snapshot") {
      const before = membership(share);
      const previous = share.peers.get(wire.peer);
      share.peers.set(wire.peer, wire.subscriptions);
      for (const entry of wire.subscriptions) if (!share.cursors.has(entry.url)) share.cursors.set(entry.url, entry.after_cursor);
      watchPeer(share, wire.peer);
      replaceMembership(share, before);
      if (share.leading) for (const entry of wire.subscriptions) if (share.opened.has(entry.url) && !previous?.some((entryBefore) => entryBefore.url === entry.url)) share.channel.postMessage({ kind: "open", url: entry.url, peer: wire.peer } satisfies Wire);
      return;
    }
    if (!share.leading) apply(share, wire);
  };
  void navigator.locks.request(`perdura-events-peer:${share.peer}`, { signal: share.lifetime.signal }, async () => {
    const lifetime = new Promise<void>((resolve) => { share.releasePeer = resolve; });
    announce(share);
    requestLead(share);
    await lifetime;
  }).catch((failure: unknown) => lockFailure(share, failure));
  return share;
}
export function openManagedEventSource(options: EventSourceLifecycleOptions): ManagedEventSource {
  const resource = new URL(options.url, options.api.rootUrl());
  if (resource.origin !== new URL(options.api.rootUrl()).origin) throw new Error("Event subscriptions must target the selected backend.");
  const cursor = resource.searchParams.get("after_cursor") ?? "";
  resource.searchParams.delete("after_cursor");
  const url = `${resource.pathname}${resource.search}`;
  let share = shares.get(options.api.rootUrl());
  if (share === undefined) {
    share = start(options.api, url, options, cursor);
    shares.set(options.api.rootUrl(), share);
  } else {
    const before = membership(share);
    const local = share.locals.get(url) ?? new Set<Subscriber>();
    local.add(options); share.locals.set(url, local);
    if (!share.cursors.has(url)) share.cursors.set(url, cursor);
    announce(share);
    replaceMembership(share, before);
    if (share.opened.has(url)) options.onOpen?.();
  }
  return { close: () => { if (!share.released) drop(share, url, options); } };
}
