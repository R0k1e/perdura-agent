// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { useChannelActivityQuery, useChannelMessagesQuery, useContextChannelsQuery } from "./channelQueries";
import { queryIsContextOwned } from "@/infra/query/keys";
import { flattenChannelActivityPages, flattenChannelMessagePages } from "@/infra/channelMessagePagination";

function message(number: number, position: number) {
  return { channel: "channel", message_id: String(number), observation_position: position, created_at: number, data: { kind: "text", text: String(number) }, attachments: [], inference_inbox_deliveries: [], meta: { name: "message.text", origin: null, sender_endpoint_id: "user", sender_name: "User", sender_is_user: true, sender_identity: { endpoint_id: "user", endpoint_kind: "user", display_name: "User", avatar_label: "U", is_user: true } } };
}

describe("Context Channel HTTP boundary", () => {
  it("retains head messages that age into history while an older page is in flight", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    let generation = 1;
    let finishOlder: ((response: Response) => void) | undefined;
    const row = (number: number) => message(number, generation);
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
      const url = new URL(String(input));
      if (url.searchParams.get("cursor") === "older") return new Promise<Response>((resolve) => { finishOlder = resolve; });
      return Response.json({ messages: generation === 1 ? [row(1)] : [row(generation), row(generation - 1)], has_more: true, next_cursor: "older", stream_cursor: String(generation) });
    });
      vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const api = createApiClient("https://remote.example");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function Probe() {
      const messages = useChannelMessagesQuery(api, "remote", "owner", "channel");
      return <button onClick={() => { void messages.fetchNextPage(); }}>{flattenChannelMessagePages(messages.data?.pages).messages.map((message) => message.message_id).join(",")}</button>;
    }
    const container = document.createElement("div"); const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>));
      await act(async () => { await vi.waitFor(() => expect(container.textContent).toBe("1"), untilObserved); });
      await act(async () => container.querySelector("button")?.click());
      for (generation = 2; generation <= 4; generation++) {
        await act(async () => { await client.invalidateQueries({ predicate: (query) => queryIsContextOwned(query.queryKey, "remote") }); });
      }
      await act(async () => finishOlder?.(Response.json({ messages: [row(0)], has_more: false, next_cursor: null, stream_cursor: "1" })));
      await act(async () => { await vi.waitFor(() => expect(container.textContent).toBe("0,1,2,3,4"), untilObserved); });
      expect(fetch.mock.calls.filter(([input]) => new URL(String(input)).searchParams.get("cursor") === "older")).toHaveLength(1);
    } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
  });
  it("cancels an in-flight owner read when its observer unmounts", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    let signal: AbortSignal | undefined;
    let started: (() => void) | undefined;
    const requested = new Promise<void>((resolve) => { started = resolve; });
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation((_input, options) => {
      signal = options?.signal ?? undefined;
      started?.();
      return new Promise<Response>((_resolve, reject) => signal?.addEventListener("abort", () => reject(new DOMException("Cancelled", "AbortError")), { once: true }));
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const api = createApiClient("https://remote.example");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function Probe() { useChannelMessagesQuery(api, "remote", "owner", "channel"); return null; }
    const root = createRoot(document.createElement("div"));
    await act(async () => { root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>); });
    await requested;
    await act(async () => root.unmount());
    expect(signal?.aborted).toBe(true);
    client.clear(); vi.restoreAllMocks();
  });
  it("reads default membership and paginates the exact Channel owner", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
      const url = new URL(String(input));
      const body = url.pathname.endsWith("/channels")
        ? [{ channel_id: "conversation", created_at: 1, is_default: true }]
        : { messages: [message(url.searchParams.has("cursor") ? 0 : 1, 1)], has_more: url.searchParams.get("cursor") === null, next_cursor: url.searchParams.get("cursor") === null ? "older" : null, stream_cursor: "live" };
      return new Response(JSON.stringify(body), { headers: { "content-type": "application/json" } });
    });
      vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const api = createApiClient("https://remote.example");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function Probe() {
      const channels = useContextChannelsQuery(api, "remote", "owner");
      const channel = channels.data?.find((item) => item.is_default)?.channel_id ?? null;
      const messages = useChannelMessagesQuery(api, "remote", "owner", channel);
      return <button onClick={() => { void messages.fetchNextPage(); }}>{messages.data?.pages.length === undefined ? 0 : messages.data.pages.length - 1}</button>;
    }
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toBe("1"), untilObserved); });
    await act(async () => container.querySelector("button")?.click());
    await act(async () => { await vi.waitFor(() => expect(container.textContent).toBe("2"), untilObserved); });
    const urls = fetch.mock.calls.map(([url]) => new URL(String(url)));
    expect(urls[0]?.pathname).toBe("/ui-api/v1/contexts/owner/channels");
    expect(urls[1]?.pathname).toBe("/ui-api/v1/contexts/owner/channels/conversation/messages");
    expect(urls[2]?.searchParams.get("cursor")).toBe("older");
    expect(container.textContent).toBe("2");
    await act(async () => { await client.invalidateQueries({ predicate: (query) => queryIsContextOwned(query.queryKey, "remote") }); });
    expect(fetch.mock.calls.map(([url]) => new URL(String(url))).filter((url) => url.searchParams.get("cursor") === "older")).toHaveLength(1);
    await act(async () => root.unmount());
    client.clear();
    vi.restoreAllMocks();
  });
  it("catches up all 120 messages in order on one refetch after an empty head", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const total = 120;
    const allNewestFirst = Array.from({ length: total }, (_, index) => message(total - index, total - index));
    let populated = false;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
      const url = new URL(String(input));
      if (!populated) {
        return Response.json({ messages: [], has_more: false, next_cursor: null, stream_cursor: "0" });
      }
      const limit = Number(url.searchParams.get("limit") ?? "50");
      const cursor = url.searchParams.get("cursor");
      const offset = cursor === null ? 0 : Number(cursor);
      const slice = allNewestFirst.slice(offset, offset + limit);
      const nextOffset = offset + slice.length;
      const hasMore = nextOffset < allNewestFirst.length;
      return Response.json({
        messages: slice,
        has_more: hasMore,
        next_cursor: hasMore ? String(nextOffset) : null,
        stream_cursor: String(total),
      });
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const api = createApiClient("https://remote.example");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let refetchHead: (() => Promise<unknown>) | undefined;
    function Probe() {
      const messages = useChannelMessagesQuery(api, "remote", "owner", "channel");
      refetchHead = () => messages.refetch();
      const ids = flattenChannelMessagePages(messages.data?.pages).messages.map((entry) => entry.message_id);
      return <div data-ready={messages.data === undefined ? "0" : "1"}>{ids.join(",")}</div>;
    }
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>));
      await act(async () => {
        await vi.waitFor(() => expect(container.querySelector("[data-ready='1']")).not.toBeNull(), untilObserved);
      });
      expect(container.textContent).toBe("");
      populated = true;
      await act(async () => { await refetchHead?.(); });
      const expected = Array.from({ length: total }, (_, index) => String(index + 1)).join(",");
      await act(async () => {
        await vi.waitFor(() => expect(container.textContent).toBe(expected), untilObserved);
      });
    } finally {
      await act(async () => root.unmount());
      client.clear();
      vi.restoreAllMocks();
    }
  });
  it("catches up all 120 activity items in order on one refetch after an empty head", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const total = 120;
    const allNewestFirst = Array.from({ length: total }, (_, index) => {
      const orderKey = total - index;
      return {
        kind: "message",
        order_key: orderKey,
        recorded_at: orderKey,
        message: message(orderKey, orderKey),
        code_run: null,
        group_duration_ms: null,
      };
    });
    let populated = false;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
      const url = new URL(String(input));
      if (!populated) {
        return Response.json({ items: [], has_more: false, next_cursor: null, stream_cursor: "0" });
      }
      const limit = Number(url.searchParams.get("limit") ?? "50");
      const cursor = url.searchParams.get("cursor");
      const offset = cursor === null ? 0 : Number(cursor);
      const slice = allNewestFirst.slice(offset, offset + limit);
      const nextOffset = offset + slice.length;
      const hasMore = nextOffset < allNewestFirst.length;
      return Response.json({
        items: slice,
        has_more: hasMore,
        next_cursor: hasMore ? String(nextOffset) : null,
        stream_cursor: String(total),
      });
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const api = createApiClient("https://remote.example");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let refetchHead: (() => Promise<unknown>) | undefined;
    function Probe() {
      const activity = useChannelActivityQuery(api, "remote", "owner", "channel");
      refetchHead = () => activity.refetch();
      const ids = flattenChannelActivityPages(activity.data?.pages).servedMessages.messages.map((entry) => entry.message_id);
      return <div data-ready={activity.data === undefined ? "0" : "1"}>{ids.join(",")}</div>;
    }
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><Probe /></QueryClientProvider>));
      await act(async () => {
        await vi.waitFor(() => expect(container.querySelector("[data-ready='1']")).not.toBeNull(), untilObserved);
      });
      expect(container.textContent).toBe("");
      populated = true;
      await act(async () => { await refetchHead?.(); });
      const expected = Array.from({ length: total }, (_, index) => String(index + 1)).join(",");
      await act(async () => {
        await vi.waitFor(() => expect(container.textContent).toBe(expected), untilObserved);
      });
    } finally {
      await act(async () => root.unmount());
      client.clear();
      vi.restoreAllMocks();
    }
  });
});
