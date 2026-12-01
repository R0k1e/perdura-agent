import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { afterEach, expect, it, vi } from "vitest";
import { apiIsReconnecting, ConnectionError, subscribeApiConnectivity, createApiClient } from "./apiClient";

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it("keeps a read alive through network failures, with backoff, until recovery", async () => {
  vi.useFakeTimers();
  const fetch = vi.fn().mockRejectedValueOnce(new TypeError("offline")).mockRejectedValueOnce(new TypeError("relay reset")).mockResolvedValue(new Response("{}"));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const controller = new AbortController();
  const result = createApiClient("https://phone.example").fetch("/ui-api/v1/backend/section", { signal: controller.signal });
  const observed = result.then((value) => value, (error: unknown) => error);
  await vi.advanceTimersByTimeAsync(999);
  expect(fetch).toHaveBeenCalledTimes(1);
  await vi.advanceTimersByTimeAsync(1);
  expect(fetch).toHaveBeenCalledTimes(2);
  await vi.advanceTimersByTimeAsync(2000);
  expect(await observed).toBeInstanceOf(Response);
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("cancels a read during backoff without issuing another request", async () => {
  vi.useFakeTimers();
  const fetch = vi.fn().mockRejectedValue(new TypeError("offline"));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const controller = new AbortController();
  const result = createApiClient("https://phone.example").fetch("/ui-api/v1/auth/pairing/pending", { signal: controller.signal });
  const observed = result.catch((error: unknown) => error);
  await vi.advanceTimersByTimeAsync(0);
  controller.abort();
  expect(await observed).toMatchObject({ name: "AbortError" });
  await vi.advanceTimersByTimeAsync(60_000);
  expect(fetch).toHaveBeenCalledOnce();
});

it.each([401, 403, 500])("does not retry HTTP %s", async (status) => {
  vi.useFakeTimers();
  const fetch = vi.fn().mockResolvedValue(new Response("refused", { status }));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  await expect(createApiClient("https://phone.example").fetch("/ui-api/v1/backend/section", { signal: new AbortController().signal })).rejects.toMatchObject({ status });
  await vi.advanceTimersByTimeAsync(60_000);
  expect(fetch).toHaveBeenCalledOnce();
});

it("does not replay a mutation after a network failure", async () => {
  const fetch = vi.fn().mockRejectedValue(new TypeError("offline"));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  await expect(createApiClient("https://phone.example").fetch("/ui-api/v1/contexts", { method: "POST", signal: new AbortController().signal })).rejects.toMatchObject({ name: "ConnectionError" });
  expect(fetch).toHaveBeenCalledOnce();
});

it("retains reconnecting until every overlapping read recovers or is cancelled", async () => {
  vi.useFakeTimers();
  const fetch = vi.fn().mockRejectedValue(new TypeError("offline"));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const api = createApiClient("https://phone.example");
  const first = new AbortController();
  const second = new AbortController();
  const changes = vi.fn();
  const unsubscribe = subscribeApiConnectivity(api, changes);
  const one = api.fetch("/ui-api/v1/backend/section", { signal: first.signal }).catch((error: unknown) => error);
  const two = api.fetch("/ui-api/v1/contexts", { signal: second.signal }).catch((error: unknown) => error);
  await vi.advanceTimersByTimeAsync(0);
  expect(apiIsReconnecting(api)).toBe(true);
  expect(changes).toHaveBeenCalledOnce();
  first.abort();
  await one;
  expect(apiIsReconnecting(api)).toBe(true);
  second.abort();
  await two;
  expect(apiIsReconnecting(api)).toBe(false);
  expect(changes).toHaveBeenCalledTimes(2);
  unsubscribe();
});

function neverAnswers(): typeof globalThis.fetch {
  return (_input, init) => new Promise((_resolve, reject) => {
    const signal = init?.signal;
    signal?.addEventListener("abort", () => { reject(signal.reason); }, { once: true });
  });
}

it("ends admission against a refusing Host with an unreachable ConnectionError once its budget runs out", async () => {
  vi.useFakeTimers();
  const fetch = vi.fn<typeof globalThis.fetch>().mockRejectedValue(new TypeError("Failed to fetch"));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  const api = createApiClient("http://127.0.0.1:8533");
  const observed = api.fetch("/ui-api/v1/setup/status", { signal: new AbortController().signal }).catch((error: unknown) => error);
  await vi.advanceTimersByTimeAsync(0);
  expect(apiIsReconnecting(api)).toBe(true);
  await vi.advanceTimersByTimeAsync(30_000);
  const failure = await observed;
  expect(failure).toBeInstanceOf(ConnectionError);
  expect(failure).toMatchObject({ failure: { kind: "unreachable" }, rootUrl: "http://127.0.0.1:8533", endpoint: "http://127.0.0.1:8533/ui-api/v1/auth/session" });
  expect(apiIsReconnecting(api)).toBe(false);
  expect(fetch.mock.calls.every(([input]) => String(input).endsWith("/ui-api/v1/auth/session"))).toBe(true);
});

it("ends admission against a Host that never answers with a no-response ConnectionError carrying its budget", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", createDashboardTestFetch(neverAnswers(), { delegateSession: true }));
  const observed = createApiClient("http://127.0.0.1:8533").fetch("/ui-api/v1/setup/status", { signal: new AbortController().signal }).catch((error: unknown) => error);
  await vi.advanceTimersByTimeAsync(30_000);
  const failure = await observed;
  expect(failure).toBeInstanceOf(ConnectionError);
  expect(failure).toMatchObject({ failure: { kind: "no-response", budgetSeconds: 30 }, endpoint: "http://127.0.0.1:8533/ui-api/v1/auth/session" });
});

it("keeps a caller's cancellation of a budgeted wait as that caller's abort", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn<typeof globalThis.fetch>().mockRejectedValue(new TypeError("Failed to fetch")), { delegateSession: true }));
  const controller = new AbortController();
  const observed = createApiClient("http://127.0.0.1:8533").fetch("/ui-api/v1/setup/status", { signal: controller.signal }).catch((error: unknown) => error);
  await vi.advanceTimersByTimeAsync(5_000);
  controller.abort();
  expect(await observed).toMatchObject({ name: "AbortError" });
});
