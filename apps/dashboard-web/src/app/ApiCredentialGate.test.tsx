// @vitest-environment jsdom
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act, StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { ApiCredentialGate } from "./ApiCredentialGate";
import { createApiClient } from "@/infra/platform/apiClient";
import { setApiCredential, setBrowserSession } from "@/infra/platform/apiCredentials";
import { Locale, setLocale } from "@/infra/i18n/locale";
const desktopToken = vi.hoisted(() => vi.fn());
vi.mock("@/infra/platform/desktopRuntime", async (importOriginal) => ({ ...await importOriginal<typeof import("@/infra/platform/desktopRuntime")>(), readDesktopApiToken: desktopToken }));
vi.mock("./useDesktopRuntimeStatus", () => ({ useDesktopRuntimeStatus: () => ({ refusal: null, exit: null, output: [] }) }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => {
  setBrowserSession(window.location.origin, false);
  window.history.replaceState(null, "", "/");
  vi.unstubAllGlobals();
  setLocale(Locale.EN);
});

it("joins one trusted desktop credential read across StrictMode effect setup", async () => {
  window.__PERDURA_DESKTOP__ = { runtimeOrigin: "http://127.0.0.1:8765" };
  desktopToken.mockResolvedValueOnce("desktop-token");
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<StrictMode><ApiCredentialGate api={createApiClient("http://127.0.0.1:8765")} mode="desktop-app" enabled><p>Desktop work</p></ApiCredentialGate></StrictMode>));
    expect(container.textContent).toBe("Desktop work");
    expect(desktopToken).toHaveBeenCalledOnce();
  } finally {
    await act(async () => root.unmount());
    setApiCredential("http://127.0.0.1:8765", null); delete window.__PERDURA_DESKTOP__; desktopToken.mockReset();
  }
});

it("exchanges the fragment code once, clears it from history and admits the browser", async () => {
  window.history.replaceState(null, "", `/dashboard/ui#code=${"c".repeat(43)}`);
  const fetch = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  const container = document.createElement("div"); const root = createRoot(container);
  const api = createApiClient(window.location.origin);
  try {
    await act(async () => root.render(<StrictMode><ApiCredentialGate api={api} mode="web-browser" enabled><p>Protected work</p></ApiCredentialGate></StrictMode>));
    expect(container.textContent).toBe("Protected work");
    expect(window.location.pathname).toBe("/dashboard/ui");
    expect(window.location.hash).toBe("");
    expect(fetch.mock.calls.map(([url, init]) => [new URL(String(url)).pathname, init?.method])).toEqual([
      ["/ui-api/v1/auth/session", "POST"], ["/ui-api/v1/auth/session", "GET"],
    ]);
    expect(JSON.parse(String(fetch.mock.calls[0]?.[1]?.body))).toEqual({ code: "c".repeat(43) });
    expect(new Headers(fetch.mock.calls[0]?.[1]?.headers).get("Idempotency-Key")).toMatch(/^[0-9a-f-]{36}$/);
    for (const [, init] of fetch.mock.calls) {
      expect(init?.credentials).toBe("same-origin");
      expect(new Headers(init?.headers).get("Authorization")).toBeNull();
    }
  } finally { await act(async () => root.unmount()); }
});

it("admits a reopened browser through its retained cookie and shows no input after rotation", async () => {
  const fetch = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  const container = document.createElement("div"); const root = createRoot(container);
  const api = createApiClient(window.location.origin);
  try {
    await act(async () => root.render(<ApiCredentialGate api={api} mode="web-browser" enabled><p>Protected work</p></ApiCredentialGate>));
    expect(container.textContent).toBe("Protected work");
    expect(fetch.mock.calls.map(([, init]) => init?.method)).toEqual(["GET"]);
    fetch.mockImplementation(async () => new Response("{}", { status: 401 }));
    await act(async () => { await api.fetch("/ui-api/v1/attention").catch(() => undefined); });
    expect(container.querySelectorAll("input, textarea, form")).toHaveLength(0);
    expect(container.querySelector<HTMLDetailsElement>("details")?.open).toBe(false);
    expect(container.querySelector(".api-sign-in-actions button")).not.toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it.each([204, 401])("keeps a pending session check on the loading screen until a %s reply", async (status) => {
  let reply!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => { reply = resolve; });
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(() => response), { delegateSession: true }));
  const container = document.createElement("div");
  const root = createRoot(container);
  const api = createApiClient(window.location.origin);
  try {
    await act(async () => root.render(<ApiCredentialGate api={api} mode="web-browser" enabled><p data-protected>Protected work</p></ApiCredentialGate>));
    expect(container.querySelector("[role=status] .loading-indicator__ring")).not.toBeNull();
    expect(container.querySelector("h1, [data-protected]")).toBeNull();

    await act(async () => reply(new Response(null, { status })));
    expect(container.querySelector("[data-protected]") !== null).toBe(status === 204);
    expect(container.querySelector(".api-sign-in-actions button") !== null).toBe(status === 401);
    expect(container.querySelector(".loading-indicator")).toBeNull();
  } finally {
    await act(async () => root.unmount());
  }
});

it("gives a signed-out browser an actionable session check without exposing protected work", async () => {
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async () => new Response("{}", { status: 401 })), { delegateSession: true }));
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<ApiCredentialGate api={createApiClient(window.location.origin)} mode="web-browser" enabled><p data-protected>Protected work</p></ApiCredentialGate>));
    expect(container.querySelectorAll("input, textarea, form, [data-protected]")).toHaveLength(0);
    expect(container.querySelectorAll("h1")).toHaveLength(1);
    expect(container.querySelector("h1")?.textContent?.toLowerCase()).not.toContain(
      container.querySelector(".product-wordmark")?.textContent?.toLowerCase(),
    );
    expect(container.querySelectorAll(".api-sign-in-actions button")).toHaveLength(1);
  } finally { await act(async () => root.unmount()); }
});

it.each([Locale.EN, Locale.ZH_CN])("checks the existing cookie in %s without authorizing a still signed-out browser", async (locale) => {
  setLocale(locale);
  let signedIn = false;
  const fetch = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response(signedIn ? null : "{}", { status: signedIn ? 204 : 401 }));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<ApiCredentialGate api={createApiClient(window.location.origin)} mode="web-browser" enabled><p data-protected>Protected work</p></ApiCredentialGate>));
    await act(async () => container.querySelector<HTMLButtonElement>(".api-sign-in-actions button")?.click());
    expect(container.querySelector("[data-protected]")).toBeNull();
    signedIn = true;
    await act(async () => container.querySelector<HTMLButtonElement>(".api-sign-in-actions button")?.click());
    expect(container.querySelector("[data-protected]")).not.toBeNull();
    expect(fetch.mock.calls.map(([url, init]) => [new URL(String(url)).pathname, init?.method])).toEqual(Array.from({ length: 3 }, () => ["/ui-api/v1/auth/session", "GET"]));
  } finally { await act(async () => root.unmount()); }
});

it("checks the cookie after a refused handoff instead of replaying the consumed fragment", async () => {
  window.history.replaceState(null, "", `/dashboard/ui#code=${"d".repeat(43)}`);
  const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => new Response(init?.method === "GET" ? null : "{}", { status: init?.method === "GET" ? 204 : 401 }));
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<ApiCredentialGate api={createApiClient(window.location.origin)} mode="web-browser" enabled><p data-protected>Protected work</p></ApiCredentialGate>));
    expect(window.location.hash).toBe("");
    await act(async () => container.querySelector<HTMLButtonElement>(".api-sign-in-actions button")?.click());
    expect(container.querySelector("[data-protected]")).not.toBeNull();
    expect(fetch.mock.calls.map(([, init]) => init?.method)).toEqual(["POST", "GET"]);
  } finally { await act(async () => root.unmount()); }
});

it("reconnects the local desktop through its existing trusted credential reader", async () => {
  window.__PERDURA_DESKTOP__ = { runtimeOrigin: "http://127.0.0.1:8765" };
  desktopToken.mockRejectedValueOnce(new Error("Credential read unavailable")).mockResolvedValueOnce("replacement-desktop-token");
  const fetch = vi.fn(); vi.stubGlobal("fetch", createDashboardTestFetch(fetch, { delegateSession: true }));
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<ApiCredentialGate api={createApiClient("http://127.0.0.1:8765")} mode="desktop-app" enabled><p data-protected>Desktop work</p></ApiCredentialGate>));
    expect(container.querySelectorAll("input, textarea, form, .api-sign-in-instructions")).toHaveLength(0);
    await act(async () => container.querySelector<HTMLButtonElement>(".api-sign-in-actions button")?.click());
    expect(container.querySelector("[data-protected]")).not.toBeNull();
    expect(desktopToken).toHaveBeenCalledTimes(2);
    expect(fetch).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
    setApiCredential("http://127.0.0.1:8765", null); delete window.__PERDURA_DESKTOP__; desktopToken.mockReset();
  }
});
