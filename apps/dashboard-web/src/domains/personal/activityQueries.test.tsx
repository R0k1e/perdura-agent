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
  function Reader() { reader.current = useContextActivity(createApiClient("https://owner.example"), { connectionId: "remote", contextId: "owner", inferenceId: null }, { filter: "results", range: "week", workItemId: null, eventId: null }); return null; }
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
  function Reader() { reader.current = useContextActivity(createApiClient("https://owner.example"), { connectionId: "remote", contextId: "owner", inferenceId: null }, { filter: "all", range: "all", dates, workItemId: null, eventId: null }); return null; }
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

it("reads the older pages again once a workspace that could not open does", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const { useGlobalActivity } = await import("./activityQueries");
  const damaged = { context_id: "finance", parent_context_id: "personal", layer: "workspace", title: "Finance app", unavailable_context_id: "finance", cause: "owner_failed", failure: "store_not_opened", plugins: [] };
  let unavailable = [damaged];
  const older: boolean[] = [];
  const sources = [{ context_id: "owner", high_water: 9 }];
  const cursor = { projection_version: 4, filter: "all", since: null, until: null, workspace_id: null, sources, before: { recorded_at: 5, context_id: "owner", source_seq: 5, source_subposition: null } };
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, init) => {
    const first = JSON.parse(String(init?.body)).cursor === null;
    if (!first) older.push(unavailable.length > 0);
    return Response.json({ filter: "all", sources, items: [], next_cursor: first ? cursor : null, ordering: "recorded_time_desc", projection_version: 4, unavailable });
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const reader: { current: ReturnType<typeof useGlobalActivity> | null } = { current: null };
  function Reader() { reader.current = useGlobalActivity(createApiClient("https://owner.example"), "remote", { filter: "all", range: "all", dates: null }); return null; }
  const root = createRoot(document.createElement("div"));
  const readOlder = async () => {
    await vi.waitFor(async () => { await act(async () => {}); expect(reader.current?.hasNextPage).toBe(true); }, untilObserved);
    await act(async () => { await reader.current?.fetchNextPage(); });
  };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Reader /></QueryClientProvider>));
    await readOlder();
    unavailable = [];
    await act(async () => { await reader.current?.refetch(); });
    await readOlder();
    expect(older).toEqual([true, false]);
    expect(reader.current?.data?.pages.flatMap(page => page.unavailable ?? [])).toEqual([]);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});
