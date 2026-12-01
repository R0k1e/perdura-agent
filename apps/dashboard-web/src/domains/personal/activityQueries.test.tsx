// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { rangeSince, useContextActivity } from "./activityQueries";

const page = (cursor: string | null) => ({ context_id: "owner", filter: "results", creation_evidence: "not_applicable", source_high_water: 9, items: [], next_cursor: cursor });

it("asks for the range's lower bound and the type filter, and repeats that bound on the next page", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const requests: URL[] = [];
  let releaseHead: () => void = () => { throw new Error("The head response gate is not initialized"); };
  const headResponse = new Promise<void>((resolve) => { releaseHead = resolve; });
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const url = new URL(String(input));
    requests.push(url);
    if (url.searchParams.get("cursor") === null) await headResponse;
    return Response.json(page(url.searchParams.get("cursor") === null ? "next" : null));
  });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const reader: { current: ReturnType<typeof useContextActivity> | null } = { current: null };
  function Reader() { reader.current = useContextActivity(createApiClient("https://owner.example"), { connectionId: "remote", contextId: "owner", runId: null }, { filter: "results", range: "week", workItemId: null, eventId: null }); return null; }
  const container = document.createElement("div"); const root = createRoot(container);
  const now = new Date("2026-10-27T12:00:00Z");
  vi.setSystemTime(now);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Reader /></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(requests).toHaveLength(1), untilObserved); });
    expect(reader.current?.isPending).toBe(true);
    expect(reader.current?.hasNextPage).toBe(false);
    await act(async () => { releaseHead(); });
    await vi.waitFor(async () => {
      await act(async () => {});
      expect(reader.current?.hasNextPage).toBe(true);
    }, untilObserved);
    const since = Number(requests[0]?.searchParams.get("since"));
    expect(requests[0]?.searchParams.get("filter")).toBe("results");
    expect(since).toBe(now.getTime() / 1000 - 7 * 86_400);
    await act(async () => { await reader.current?.fetchNextPage(); });
    expect(requests).toHaveLength(2);
    expect(requests[1]?.searchParams.get("cursor")).toBe("next");
    expect(Number(requests[1]?.searchParams.get("since"))).toBe(since);
  } finally { releaseHead(); await act(async () => root.unmount()); client.clear(); vi.useRealTimers(); vi.restoreAllMocks(); }
});

it("bounds today at the local start of the day and leaves all time unbounded", () => {
  const noon = new Date(2026, 9, 27, 12, 30).getTime();
  expect(rangeSince("today", noon)).toBe(new Date(2026, 9, 27).getTime() / 1000);
  expect(rangeSince("all", noon)).toBeNull();
});

it("replaces a scheduled shell row when a live refresh moves it ahead of a frozen page", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const associations = { plans: { availability: "available", references: [] }, results: { availability: "available", references: [] } };
  const head = {
    kind: "creation", context_id: "owner", message_id: "created", recorded_at: 10, source_seq: 1,
    category: "progress", associations, detail: { kind: "raw_message", context_id: "owner", message_id: "created" },
  };
  const scheduled = (count: number, recorded_at: number) => ({
    kind: "event_fired", context_id: "owner", event_id: "timer", message_id: `firing-${count}`,
    recorded_at, source_kind: "timer", action_kind: "spawn", source_seq: count, source: null,
    category: "progress", associations, detail: { kind: "event_activity", context_id: "owner", event_id: "timer", activity_id: `firing-${count}` },
    spawn: { occurrence_count: count, attempted_count: count, coalesced_count: 0, latest_status: "completed", executing_seconds: count, model_calls: 0 },
  });
  let refreshed = false;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async input => {
    const cursor = new URL(String(input)).searchParams.get("cursor");
    if (cursor === "older") return Response.json({ ...page(null), items: [scheduled(2, 9)] });
    if (refreshed) return Response.json({ ...page(null), items: [scheduled(4, 11), head] });
    return Response.json({ ...page("older"), items: [head] });
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const reader: { current: ReturnType<typeof useContextActivity> | null } = { current: null };
  function Reader() { reader.current = useContextActivity(createApiClient("https://owner.example"), { connectionId: "remote", contextId: "owner", runId: null }, { filter: "all", range: "all", workItemId: null, eventId: null }); return null; }
  const root = createRoot(document.createElement("div"));
  const visible = () => reader.current?.data?.pages.flatMap(entry => entry.items).map(item => item.message_id);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Reader /></QueryClientProvider>));
    await vi.waitFor(async () => { await act(async () => {}); expect(reader.current?.hasNextPage).toBe(true); }, untilObserved);
    await act(async () => { await reader.current?.fetchNextPage(); });
    await vi.waitFor(async () => { await act(async () => {}); expect(visible()).toEqual(["created", "firing-2"]); }, untilObserved);
    refreshed = true;
    await act(async () => { await reader.current?.refetch(); });
    await vi.waitFor(async () => { await act(async () => {}); expect(visible()).toEqual(["firing-4", "created"]); }, untilObserved);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it("applies picked dates before exact-owner paging and retains both bounds", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const { briefingWindow, useContextActivity } = await import("./activityQueries");
  const requests: URL[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async input => {
    const url = new URL(String(input)); requests.push(url);
    return Response.json(page(url.searchParams.get("cursor") === null ? "next" : null));
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const reader: { current: ReturnType<typeof useContextActivity> | null } = { current: null };
  let dates = { from: "2026-11-01", through: "2026-11-01" };
  function Reader() { reader.current = useContextActivity(createApiClient("https://owner.example"), { connectionId: "remote", contextId: "owner", runId: null }, { filter: "all", range: "all", dates, workItemId: null, eventId: null }); return null; }
  const root = createRoot(document.createElement("div"));
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Reader /></QueryClientProvider>));
    await vi.waitFor(async () => { await act(async () => {}); expect(reader.current?.hasNextPage).toBe(true); }, untilObserved);
    await act(async () => { await reader.current?.fetchNextPage(); });
    const first = briefingWindow("2026-11-01");
    expect(requests.map(url => [url.pathname, Number(url.searchParams.get("since")), Number(url.searchParams.get("until")), url.searchParams.get("cursor")])).toEqual([
      ["/ui-api/v1/contexts/owner/activity", first.since, first.until, null],
      ["/ui-api/v1/contexts/owner/activity", first.since, first.until, "next"],
    ]);
    dates = { from: "2026-11-02", through: "2026-11-02" };
    await act(async () => root.render(<QueryClientProvider client={client}><Reader /></QueryClientProvider>));
    await vi.waitFor(() => expect(requests).toHaveLength(3), untilObserved);
    expect(requests[2]?.searchParams.get("cursor")).toBeNull();
    expect(Number(requests[2]?.searchParams.get("until"))).toBe(briefingWindow("2026-11-02").until);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it("reads the global activity of picked dates with both bounds", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const { briefingWindow, useGlobalActivity } = await import("./activityQueries");
  const bodies: { since: number | null; until: number | null; filter: string }[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    bodies.push(JSON.parse(String(init?.body)));
    return Response.json({ filter: "all", sources: [], items: [], next_cursor: null, ordering: "recorded_time_desc", projection_version: 3 });
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Reader() { useGlobalActivity(createApiClient("https://owner.example"), "remote", { filter: "all", range: "all", dates: { from: "2026-11-01", through: "2026-11-02" } }); return null; }
  const root = createRoot(document.createElement("div"));
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Reader /></QueryClientProvider>));
    await vi.waitFor(() => expect(bodies).toHaveLength(1), untilObserved);
    const window = briefingWindow("2026-11-01", "2026-11-02");
    expect([bodies[0]?.since, bodies[0]?.until, bodies[0]?.filter]).toEqual([window.since, window.until, "all"]);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});
