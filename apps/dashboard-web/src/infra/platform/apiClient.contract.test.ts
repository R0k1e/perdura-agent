import { createServer } from "node:http";
import { afterEach, expect, it, vi } from "vitest";
import { createApiClient, dashboardContractHeader, dashboardContractIdentity, DashboardContractError } from "./apiClient";
import { setApiCredential } from "./apiCredentials";

const matching = () => new Response("{}", { headers: { [dashboardContractHeader]: dashboardContractIdentity } });
afterEach(() => vi.unstubAllGlobals());

it("coalesces concurrent admission and refuses every mismatched mutation before dispatch", async () => {
  let release: (response: Response) => void = () => { throw new Error("Admission has not started"); };
  const preflight = new Promise<Response>((resolve) => { release = resolve; });
  const transport = vi.fn(async () => preflight);
  vi.stubGlobal("fetch", transport);
  const api = createApiClient("https://coalesced.example");
  const pending = Array.from({ length: 12 }, () => api.fetch("/ui-api/v1/contexts", { method: "POST" }).catch((error: unknown) => error));
  expect(transport).toHaveBeenCalledOnce();
  release(new Response("{}", { headers: { [dashboardContractHeader]: "different" } }));
  expect((await Promise.all(pending)).every((error) => error instanceof DashboardContractError)).toBe(true);
  expect(transport.mock.calls).toHaveLength(1);
});

it("keeps unauthenticated admission as sign-in rather than version failure", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response("unauthenticated", { status: 401 })));
  await expect(createApiClient("https://signin.example").fetch("/ui-api/v1/contexts")).rejects.toMatchObject({ status: 401 });
});

it("one cancelled caller does not cancel another caller's admission", async () => {
  let release: (response: Response) => void = () => { throw new Error("Admission has not started"); };
  const preflight = new Promise<Response>((resolve) => { release = resolve; });
  const transport = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith("/auth/session") ? preflight : matching());
  vi.stubGlobal("fetch", transport);
  const api = createApiClient("https://cancellation.example");
  const controller = new AbortController();
  const first = api.fetch("/ui-api/v1/contexts", { signal: controller.signal }).catch((error: unknown) => error);
  const second = api.fetch("/ui-api/v1/contexts");
  controller.abort();
  expect(await first).toMatchObject({ name: "AbortError" });
  release(matching());
  expect(await second).toBeInstanceOf(Response);
  expect(transport).toHaveBeenCalledTimes(2);
});

it("a credential replacement cannot publish or use an old admission", async () => {
  let release: (response: Response) => void = () => { throw new Error("Admission has not started"); };
  const preflight = new Promise<Response>((resolve) => { release = resolve; });
  const transport = vi.fn(async () => preflight);
  vi.stubGlobal("fetch", transport);
  const origin = "https://credential-replacement.example";
  setApiCredential(origin, "synthetic-before");
  const pending = createApiClient(origin).fetch("/ui-api/v1/contexts", { method: "POST" }).catch((error: unknown) => error);
  setApiCredential(origin, "synthetic-after");
  release(matching());
  expect(await pending).toMatchObject({ name: "AbortError" });
  expect(transport).toHaveBeenCalledOnce();
  setApiCredential(origin, null);
});

it("rechecks contract over real HTTP before a mutation after a same-origin legacy replacement", async () => {
  let legacy = false;
  const received: string[] = [];
  const server = createServer((request, response) => {
    received.push(`${request.method} ${request.url}`);
    response.writeHead(request.url === "/ui-api/v1/auth/session" ? 204 : 200, legacy ? {} : { [dashboardContractHeader]: dashboardContractIdentity });
    response.end(request.url === "/ui-api/v1/auth/session" ? undefined : "{}");
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const address = server.address();
    if (address === null || typeof address === "string") throw new Error("Missing HTTP address");
    const api = createApiClient(`http://127.0.0.1:${address.port}`);
    await api.fetch("/ui-api/v1/contexts");
    legacy = true;
    await expect(api.fetch("/ui-api/v1/contexts", { method: "POST" })).rejects.toBeInstanceOf(DashboardContractError);
    expect(received).toEqual(["GET /ui-api/v1/auth/session", "GET /ui-api/v1/contexts", "GET /ui-api/v1/auth/session"]);
    legacy = false;
    await api.fetch("/ui-api/v1/contexts", { method: "POST" });
    expect(received.slice(-2)).toEqual(["GET /ui-api/v1/auth/session", "POST /ui-api/v1/contexts"]);
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
});

it("releases the shared admission when its last caller cancels", async () => {
  const cancelled = new Promise<void>((resolve) => {
    vi.stubGlobal("fetch", vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => new Promise<Response>((_complete, reject) => {
      const signal = init?.signal;
      if (signal == null) throw new Error("Admission needs a bounded signal");
      signal.addEventListener("abort", () => { resolve(); reject(signal.reason); }, { once: true });
    })));
  });
  const controller = new AbortController();
  const pending = createApiClient("https://last-caller.example").fetch("/ui-api/v1/contexts", { signal: controller.signal }).catch((error: unknown) => error);
  controller.abort();
  expect(await pending).toMatchObject({ name: "AbortError" });
  await cancelled;
});

it.each(["sign-in-codes", "pairing-codes"])("admits authenticated auth/%s writes before dispatch", async (path) => {
  const transport = vi.fn(async () => new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", transport);
  await expect(createApiClient("https://auth-admission.example").fetch(`/ui-api/v1/auth/${path}`, { method: "POST" })).rejects.toBeInstanceOf(DashboardContractError);
  expect(transport).toHaveBeenCalledOnce();
});

it.each([200, 503])("cancels an incompatible streamed response before refusing status %s", async (status) => {
  const cancel = vi.fn();
  const stream = new ReadableStream<Uint8Array>({ cancel });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (String(input).endsWith("/auth/session")) return new Response(null, { status: 204, headers: { [dashboardContractHeader]: dashboardContractIdentity } });
    if (String(input).endsWith("/contexts")) return matching();
    return new Response(stream, { status, headers: { [dashboardContractHeader]: "replacement-contract", "Content-Type": "text/event-stream" } });
  }));
  const api = createApiClient("https://stream-replacement.example");
  await api.fetch("/ui-api/v1/contexts");
  await expect(api.fetch("/ui-api/v1/events/stream", { headers: { Accept: "text/event-stream" } })).rejects.toBeInstanceOf(DashboardContractError);
  expect(cancel).toHaveBeenCalledOnce();
});

it("keeps contract refusal primary when disposing its body fails", async () => {
  const disposalFailure = new Error("Stream disposal failed");
  const stream = new ReadableStream<Uint8Array>({ cancel() { throw disposalFailure; } });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(stream, { headers: { [dashboardContractHeader]: "replacement-contract" } })));
  const failure: unknown = await createApiClient("https://disposal-failure.example").fetch("/ui-api/v1/contexts").catch((error: unknown) => error);
  expect(failure).toBeInstanceOf(DashboardContractError);
  expect(failure).toMatchObject({ cause: disposalFailure });
});
