import { untilObserved } from "@/__tests__/observedUpdate";
import { createServer } from "node:http";
import { expect, it, vi } from "vitest";
import { dashboardContextCreate } from "@/generated/ui/client";
import { createApiClient, dashboardContractHeader, dashboardContractIdentity } from "./apiClient";
import { ApiError, apiErrorFromResponse } from "./apiError";
import { setBrowserSession } from "./apiCredentials";

it("retains only origin and path and bounds server metadata in HTTP diagnostics", async () => {
  const error = await apiErrorFromResponse(new Response("refused", { status: 405, headers: { "X-Request-ID": "x".repeat(600) } }), { method: "POST", url: "https://account:password@selected.example/ui-api/v1/contexts?token=secret#private" }); // pragma: allowlist secret -- synthetic URL proves userinfo is removed from diagnostics.
  expect(error.transport?.url).toBe("https://selected.example/ui-api/v1/contexts");
  expect(error.transport?.requestId).toBe("x".repeat(512));
});

it("retains the selected server's method refusal through the generated create client", async () => {
  const received: string[] = [];
  const server = createServer((request, response) => {
    received.push(`${request.method} ${request.url}`);
    if (request.url === "/ui-api/v1/auth/session") {
      response.writeHead(204, { [dashboardContractHeader]: dashboardContractIdentity });
      response.end();
      return;
    }
    response.writeHead(405, { Allow: "GET", "Content-Type": "text/plain", "X-Request-ID": "selected-refusal" });
    response.end("Method Not Allowed");
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const address = server.address();
    if (address === null || typeof address === "string") throw new Error("Missing HTTP address");
    const origin = `http://127.0.0.1:${address.port}`;
    const failure: unknown = await dashboardContextCreate({ name: "知识管理", instructions: "管理我的个人知识库" }, { headers: { "Idempotency-Key": "selected-create" } }, createApiClient(origin).fetch).catch((error: unknown) => error);
    expect(received).toEqual(["GET /ui-api/v1/auth/session", "POST /ui-api/v1/contexts"]);
    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).toMatchObject({ status: 405, transport: { method: "POST", url: `${origin}/ui-api/v1/contexts`, contentType: "text/plain", allow: "GET", requestId: "selected-refusal" } });
  } finally {
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
});

it("does not re-admit the Dashboard session because a caller cancelled a read", async () => {
  const received: string[] = [];
  const server = createServer((request, response) => {
    received.push(`${request.method} ${request.url}`);
    if (request.url === "/ui-api/v1/slow") return;
    const identity = { [dashboardContractHeader]: dashboardContractIdentity };
    if (request.url === "/ui-api/v1/auth/session") { response.writeHead(204, identity); response.end(); return; }
    response.writeHead(200, { ...identity, "Content-Type": "application/json" });
    response.end("{}");
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const address = server.address();
    if (address === null || typeof address === "string") throw new Error("Missing HTTP address");
    const api = createApiClient(`http://127.0.0.1:${address.port}`);
    const controller = new AbortController();
    const slow = api.fetch("/ui-api/v1/slow", { signal: controller.signal }).catch((error: unknown) => error);
    await vi.waitFor(() => expect(received).toContain("GET /ui-api/v1/slow"), untilObserved);
    controller.abort();
    await slow;
    await api.fetch("/ui-api/v1/fast");
    expect(received.filter((entry) => entry === "GET /ui-api/v1/auth/session")).toHaveLength(1);
  } finally {
    server.closeAllConnections();
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
});

async function withSessionServer(run: (origin: string, received: string[]) => Promise<void>): Promise<void> {
  const received: string[] = [];
  const server = createServer((request, response) => {
    received.push(`${request.method} ${request.url}`);
    const identity = { [dashboardContractHeader]: dashboardContractIdentity };
    if (request.url === "/ui-api/v1/auth/session") { response.writeHead(204, identity); response.end(); return; }
    response.writeHead(200, { ...identity, "Content-Type": "application/json" });
    response.end("{}");
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  try {
    const address = server.address();
    if (address === null || typeof address === "string") throw new Error("Missing HTTP address");
    await run(`http://127.0.0.1:${address.port}`, received);
  } finally {
    server.closeAllConnections();
    await new Promise<void>((resolve, reject) => server.close((error) => error ? reject(error) : resolve()));
  }
}
const sessionRequests = (received: string[]) => received.filter((entry) => entry === "GET /ui-api/v1/auth/session").length;

it("admits the Dashboard session once for several clients of one API root", async () => {
  await withSessionServer(async (origin, received) => {
    const first = createApiClient(origin);
    const second = createApiClient(origin);
    await Promise.all([first.fetch("/ui-api/v1/one"), second.fetch("/ui-api/v1/two")]);
    await second.fetch("/ui-api/v1/three");
    await createApiClient(origin).fetch("/ui-api/v1/four");
    expect(sessionRequests(received)).toBe(1);
  });
});

it("admits again for every client of a root after the credentials change", async () => {
  await withSessionServer(async (origin, received) => {
    const first = createApiClient(origin);
    const second = createApiClient(origin);
    await first.fetch("/ui-api/v1/one");
    setBrowserSession(origin, true);
    await Promise.all([first.fetch("/ui-api/v1/two"), second.fetch("/ui-api/v1/three")]);
    expect(sessionRequests(received)).toBe(2);
  });
});

it("admits independently for different API roots", async () => {
  await withSessionServer(async (origin, received) => {
    await withSessionServer(async (other, otherReceived) => {
      await createApiClient(origin).fetch("/ui-api/v1/one");
      await createApiClient(other).fetch("/ui-api/v1/one");
      expect([sessionRequests(received), sessionRequests(otherReceived)]).toEqual([1, 1]);
    });
  });
});
