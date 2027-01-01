// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
vi.mock("@/infra/eventSourceLifecycle", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/eventSourceLifecycle")>(),
  openManagedEventSource: (await import("../../../tests/support/mockEventStream")).mockEventStream,
}));

import { NativeProjectionReconciler, PROJECTION_COALESCE_MS } from "@/app/NativeProjectionReconciler";
import { createApiClient } from "@/infra/platform/apiClient";
import { ChannelMessageView } from "@/generated/ui/schemas";
import { useChannelMessagesQuery } from "@/domains/channels/channelQueries";
import { useChannelChatEvents } from "@/domains/chat/useLiveChannelMessages";
import { flattenChannelMessagePages } from "@/infra/channelMessagePagination";
import { InteractionCard } from "@/domains/chat/InteractionCards";
import { pendingInteractionMessageIds } from "@/domains/chat/channelChatViewModel";
import { PendingDecision } from "./PendingDecision";

const api = vi.hoisted(() => ({ client: null as ReturnType<typeof import("@/infra/platform/apiClient").createApiClient> | null }));
const client = () => api.client ??= createApiClient("https://one");
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ connectionId: "one", api: client() }) }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({ connectionBook: { entries: [{ id: "one", apiBaseUrl: "https://one" }] } }) }));
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ clientFor: () => client() }) }));

class ProjectionSource extends EventTarget {
  static instances: ProjectionSource[] = [];
  onopen: (() => void) | null = null;
  close = vi.fn();
  constructor(readonly url: string) { super(); ProjectionSource.instances.push(this); }
  changed(contextId: string, families: readonly string[]) { this.dispatchEvent(new MessageEvent("changed", { data: JSON.stringify({ kind: "changed", families, context_id: contextId, cursor: null }) })); }
}

const CONTEXT = "work-1";
const CHANNEL = "channel-1";
const REQUEST = "request-1";

/** The Host's one plugin request, answered once anyone answers it. */
function host() {
  let position = 1;
  let answered = false;
  const request = {
    intent: "approval", goal_epoch: 0, title: "Install or enable a plugin",
    permissions: [{ boundaries: ["plugin-change"], reason: "installing or enabling a plugin", requirements: [{ level: "read_write", object: { kind: "plugin_binding", instance_id: "local", context_id: CONTEXT, package_name: "hn-top10" } }], plugin: { action: "install", display_name: "Hn Top10", description: "Top stories", version: "0.1.0", source: "workspace", content_digest: "ab".repeat(32) } }],
    allow_always: true, allow_task: true, scope_options: [], always_allow: [{ kind: "plugin-change", target: "hn-top10", extent: "exact" }], blocks: [], waits_for_decision: true,
    allow_comment: true, comment_placeholder: "", approve_label: "Allow once", always_label: "Always allow", deny_label: "Deny",
  };
  const page = () => ({
    messages: [ChannelMessageView.parse({
      channel: CHANNEL, message_id: REQUEST, observation_position: position,
      meta: { name: "communication.interaction_requested", origin: null, sender_endpoint_id: `context:${CONTEXT}`, sender_name: "Agent", sender_is_user: false, sender_identity: { endpoint_id: `context:${CONTEXT}`, endpoint_kind: "context", display_name: "Agent", transport_label: null, avatar_label: "A", is_user: false } },
      data: { kind: "interaction_request", context_id: CONTEXT, inference_id: "run-1", lifecycle: { state: answered ? "answered" : "awaiting_response", delivery_id: "", provider_message_id: "", error: null }, request },
      attachments: [], inference_inbox_deliveries: [], created_at: 1,
    })],
    has_more: false, next_cursor: null, stream_cursor: "cursor",
  });
  const answer = () => { answered = true; position += 1; };
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith(`/channels/${CHANNEL}/messages`)) return Response.json(page());
    if (url.pathname.endsWith("/channels/messages/respond") && init?.method === "POST") {
      answer();
      return Response.json({ status: "ok", context_id: CONTEXT, message_id: "answer-1", inference_id: "run-1" });
    }
    return new Response("{}", { status: 404, headers: { "Content-Type": "application/json" } });
  });
  return { fetch, answer, answers: () => fetch.mock.calls.filter(([, init]) => init?.method === "POST").map(([, init]) => JSON.parse(String(init?.body)) as { response: { decision: string } }) };
}

/** The conversation's own view of the request: its card and the pending count. */
function ConversationView() {
  const query = useChannelMessagesQuery(client(), "one", CONTEXT, CHANNEL);
  const events = useChannelChatEvents(flattenChannelMessagePages(query.data?.pages).messages, { apiRootUrl: client().rootUrl(), target: { connectionId: "one", contextId: CONTEXT, inferenceId: null } });
  return <section data-view="conversation" data-pending={pendingInteractionMessageIds(events).length}>
    {events.map(event => event.interactionRequest === null ? null : <InteractionCard key={event.messageId} event={event} checklist={[]} context={{ contextId: CONTEXT, api: client() }} footer={null} />)}
  </section>;
}

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); api.client = null; });

async function renderViews(fetch: typeof globalThis.fetch) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  vi.stubGlobal("EventSource", ProjectionSource);
  ProjectionSource.instances = [];
  const queries = new QueryClient();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={queries}><NativeProjectionReconciler>
    <section data-view="home"><PendingDecision connectionId="one" contextId={CONTEXT} channelId={CHANNEL} messageId={REQUEST} /></section>
    <ConversationView />
  </NativeProjectionReconciler></QueryClientProvider>));
  const view = (name: string) => container.querySelector<HTMLElement>(`[data-view="${name}"]`)!;
  await vi.waitFor(() => expect(view("home").querySelector("[data-decision]")).not.toBeNull(), untilObserved);
  await vi.waitFor(() => expect(view("conversation").dataset.pending).toBe("1"), untilObserved);
  return { container, root, view, cleanup: async () => { await act(async () => root.unmount()); queries.clear(); container.remove(); } };
}

describe("a decided request leaves every open view", () => {
  it("follows an answer given elsewhere through the stream, in Home and in the conversation", async () => {
    const server = host();
    const { view, cleanup } = await renderViews(server.fetch);
    try {
      server.answer();
      await act(async () => {
        ProjectionSource.instances[0]?.changed(CONTEXT, ["conversation", "attention", "contexts"]);
        await new Promise(resolve => setTimeout(resolve, PROJECTION_COALESCE_MS + 20));
      });
      await vi.waitFor(() => {
        expect(view("home").querySelector("[data-decision]")).toBeNull();
        expect(view("conversation").querySelector("[data-decision]")).toBeNull();
        expect(view("conversation").dataset.pending).toBe("0");
      }, untilObserved);
      expect(view("conversation").querySelector(".approval-decision")).not.toBeNull();
    } finally { await cleanup(); }
  });

  it("collapses the answered card to its record and drops the count in the other view", async () => {
    const server = host();
    const { view, cleanup } = await renderViews(server.fetch);
    try {
      await act(async () => view("home").querySelector<HTMLButtonElement>('[data-decision="for_task"]')?.click());
      expect(server.answers().map(item => item.response.decision)).toEqual(["for_task"]);
      await vi.waitFor(() => {
        expect(view("home").querySelector(".approval-decision")).not.toBeNull();
        expect(view("conversation").dataset.pending).toBe("0");
        expect(view("conversation").querySelector("[data-decision]")).toBeNull();
      }, untilObserved);
    } finally { await cleanup(); }
  });
});
