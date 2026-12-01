import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
/**
 * @vitest-environment jsdom
 * @vitest-environment-options { "url": "https://phone.example.ts.net/dashboard/ui" }
 */
import { act, StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { ApiCredentialGate } from "./ApiCredentialGate";
import { createApiClient } from "@/infra/platform/apiClient";
import { setBrowserSession } from "@/infra/platform/apiCredentials";

vi.mock("./useDesktopRuntimeStatus", () => ({
  useDesktopRuntimeStatus: () => ({ refusal: null, exit: null, output: [] }),
}));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => {
  window.sessionStorage.clear();
  setBrowserSession(window.location.origin, false);
  window.history.replaceState(null, "", "/dashboard/ui");
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it.each(["expired", "denied"])("shows the matching code and stops waiting when %s", async (ending) => {
  window.history.replaceState(null, "", `/dashboard/ui#code=${"c".repeat(43)}`);
  const pending = { pairing_id: "waiting", display_code: "AB3K", status: "pending", expires_in_seconds: ending === "denied" ? 10 : 0.1 };
  let finish: () => void = () => { throw new Error("The terminal event must be initialized"); };
  const terminal = new Promise<void>((resolve) => { finish = resolve; });
  let deny = false;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), window.location.origin).pathname;
    if (ending === "expired" && path.endsWith("/waiting")) init?.signal?.addEventListener("abort", finish, { once: true });
    if (path === "/ui-api/v1/auth/pairing" || !deny) return Response.json(pending);
    finish();
    return Response.json({ error: { code: "unauthenticated", message: "Pairing refused" } }, { status: 401 });
  });
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  // The code's deadline runs on the test's clock, so it passes only after the
  // waiting state was observed rather than whenever the render happens to end.
  if (ending === "expired") vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<ApiCredentialGate api={createApiClient(window.location.origin)} mode="web-browser" enabled><p>Protected work</p></ApiCredentialGate>));
    expect(container.querySelector('[role="status"]')).not.toBeNull();
    expect(container.querySelector(".pairing-code")?.textContent).toBe(pending.display_code);
    if (ending === "denied") {
      deny = true;
      // Let the next poll observe the refusal before the code's deadline.
    }
    await act(async () => {
      if (ending === "expired") vi.advanceTimersByTime(Math.ceil(pending.expires_in_seconds * 1000));
      await terminal;
    });
    expect(container.querySelector(".pairing-code")).toBeNull();
    expect(container.querySelector("article [role=status]")).not.toBeNull();
    expect(container.querySelector("article button")).not.toBeNull();
    const polls = fetch.mock.calls.filter(([url]) => String(url).endsWith("/waiting"));
    expect(polls).toHaveLength(ending === "expired" ? 1 : 2);
  } finally {
    await act(async () => root.unmount());
  }
});

it("pairs a Funnel origin with the fragment code then admits the browser", async () => {
  const pairingId = "pending-1";
  window.history.replaceState(null, "", `/dashboard/ui#code=${"c".repeat(43)}`);
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), window.location.origin);
    if (url.pathname === "/ui-api/v1/auth/pairing" && init?.method === "POST") {
      return new Response(
        JSON.stringify({
          pairing_id: pairingId,
          display_code: "AB3K",
          status: "pending",
          expires_in_seconds: 600,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (
      url.pathname === `/ui-api/v1/auth/pairing/${pairingId}` &&
      (init?.method === "GET" || init?.method === undefined)
    ) {
      return new Response(null, { status: 204 });
    }
    if (url.pathname === "/ui-api/v1/auth/session" && init?.method === "GET") {
      return new Response(null, { status: 204 });
    }
    return new Response("{}", { status: 500 });
  });
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  const container = document.createElement("div");
  const root = createRoot(container);
  const api = createApiClient(window.location.origin);
  try {
    await act(async () =>
      root.render(
        <StrictMode>
          <ApiCredentialGate api={api} mode="web-browser" enabled>
            <p>Protected work</p>
          </ApiCredentialGate>
        </StrictMode>,
      ),
    );
    expect(container.textContent).toBe("Protected work");
    expect(window.location.hash).toBe("");
    expect(
      fetch.mock.calls.map(([url, init]) => [
        new URL(String(url), window.location.origin).pathname,
        init?.method ?? "GET",
      ]),
    ).toEqual([
      ["/ui-api/v1/auth/pairing", "POST"],
      [`/ui-api/v1/auth/pairing/${pairingId}`, "GET"],
      ["/ui-api/v1/auth/session", "GET"],
    ]);
    expect(JSON.parse(String(fetch.mock.calls[0]?.[1]?.body))).toEqual({
      code: "c".repeat(43),
    });
    expect(
      new Headers(fetch.mock.calls[0]?.[1]?.headers).get("Idempotency-Key"),
    ).toMatch(/^[0-9a-f-]{36}$/);
  } finally {
    await act(async () => root.unmount());
  }
});

it("keeps pairing through relay failures and clears the reconnecting state on recovery", async () => {
  vi.useFakeTimers();
  window.history.replaceState(null, "", `/dashboard/ui#code=${"c".repeat(43)}`);
  let polls = 0;
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/auth/pairing")) return Response.json({ pairing_id: "relay", display_code: "AB3K", status: "pending", expires_in_seconds: 600 });
    if (path.endsWith("/relay") && ++polls <= 2) throw new TypeError("relay unavailable");
    return new Response(null, { status: 204 });
  });
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  const rootElement = document.createElement("div");
  const root = createRoot(rootElement);
  const api = createApiClient(window.location.origin);
  try {
    await act(async () => root.render(<ApiCredentialGate api={api} mode="web-browser" enabled><p>Protected work</p></ApiCredentialGate>));
    expect(rootElement.querySelector('[role="status"] .loading-indicator__ring')).not.toBeNull();
    expect(rootElement.querySelector(".pairing-code")).toBeNull();
    expect(rootElement.querySelector('[role="alert"]')).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(polls).toBe(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(rootElement.textContent).toBe("Protected work");
    expect(polls).toBe(3);
  } finally {
    await act(async () => root.unmount());
    vi.useRealTimers();
  }
});

it("resumes a pending pairing after the page reloads without the sign-in link", async () => {
  window.history.replaceState(null, "", `/dashboard/ui#code=${"c".repeat(43)}`);
  let approved = false;
  let cookie = false;
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), window.location.origin).pathname;
    if (path === "/ui-api/v1/auth/pairing" && init?.method === "POST") return Response.json({ pairing_id: "reloaded", display_code: "AB3K", status: "pending", expires_in_seconds: 600 });
    if (path === "/ui-api/v1/auth/pairing/reloaded") {
      if (!approved) return Response.json({ pairing_id: "reloaded", display_code: "AB3K", status: "pending", expires_in_seconds: 590 });
      cookie = true;
      return new Response(null, { status: 204 });
    }
    if (path === "/ui-api/v1/auth/session") return cookie ? new Response(null, { status: 204 }) : Response.json({ error: { code: "unauthenticated", message: "Signed out" } }, { status: 401 });
    return new Response("{}", { status: 500 });
  });
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  const render = async () => {
    const container = document.createElement("div");
    const mounted = createRoot(container);
    await act(async () => mounted.render(<ApiCredentialGate api={createApiClient(window.location.origin)} mode="web-browser" enabled><p>Protected work</p></ApiCredentialGate>));
    return { container, unmount: () => act(async () => mounted.unmount()) };
  };
  const first = await render();
  expect(first.container.querySelector(".pairing-code")?.textContent).toBe("AB3K");
  await first.unmount();
  // The reload: the link's fragment is gone, the computer approves meanwhile.
  expect(window.location.hash).toBe("");
  approved = true;
  const second = await render();
  try {
    expect(second.container.textContent).toBe("Protected work");
    expect(fetch.mock.calls.filter(([url, init]) => String(url).endsWith("/auth/pairing") && init?.method === "POST")).toHaveLength(1);
  } finally {
    await second.unmount();
  }
});
