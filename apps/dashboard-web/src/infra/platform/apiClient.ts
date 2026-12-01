import type { ClientHostKind } from "@/app/env";
import { apiErrorFromResponse } from "./apiError";
import { desktopRuntimeOrigin } from "./desktopRuntime";
import { apiCredentialRevision, hasApiAuthentication, readApiCredential, setApiCredential, setBrowserSession } from "./apiCredentials";

export const dashboardContractIdentity: string = import.meta.env.VITE_PERDURA_DASHBOARD_CONTRACT_IDENTITY;
export const dashboardContractHeader = "X-Perdura-Dashboard-Contract";

export class DashboardContractError extends Error {
  constructor(options?: ErrorOptions) {
    super("Dashboard and Host versions differ. Restart the Host, then reload this page or update the desktop or mobile app to the same release.", options);
    this.name = "DashboardContractError";
  }
}

async function rejectContractResponse(response: Response): Promise<never> {
  try {
    await response.body?.cancel();
  } catch (cause: unknown) {
    throw new DashboardContractError({ cause });
  }
  throw new DashboardContractError();
}

async function waitForAdmission(admission: Promise<void>, signal: AbortSignal | null | undefined): Promise<void> {
  if (signal == null) return admission;
  signal.throwIfAborted();
  await new Promise<void>((resolve, reject) => {
    const abort = () => { signal.removeEventListener("abort", abort); reject(signal.reason); };
    signal.addEventListener("abort", abort, { once: true });
    admission.then(() => { signal.removeEventListener("abort", abort); resolve(); }, (error: unknown) => { signal.removeEventListener("abort", abort); reject(error); });
    if (signal.aborted) abort();
  });
}

function sanitizeBaseUrl(baseUrl: string): string {
  return baseUrl.endsWith("/") ? baseUrl.slice(0, -1) : baseUrl;
}

export function resolveBaseUrl(mode: ClientHostKind, apiBaseUrl: string): string {
  const configured = apiBaseUrl.trim();
  if (configured) {
    return sanitizeBaseUrl(configured);
  }
  if (mode === "desktop-app") {
    return sanitizeBaseUrl(desktopRuntimeOrigin());
  }
  if (mode === "mobile-app") {
    throw new Error(
      "resolveBaseUrl: mobile-app requires an onboarded Tailscale Serve origin.",
    );
  }
  return window.location.origin;
}

/**
 * Why a request reached no HTTP response. `unreachable`: no connection could be
 * used (refused, offline, reset). `no-response`: the request was sent but its
 * time budget ran out before any answer.
 */
export type ConnectionFailure = { readonly kind: "unreachable" } | { readonly kind: "no-response"; readonly budgetSeconds: number };

export class ConnectionError extends Error {
  readonly rootUrl: string;
  readonly endpoint: string;
  readonly failure: ConnectionFailure;
  constructor(rootUrl: string, endpoint: string, failure: ConnectionFailure, cause: unknown) {
    super("The backend request could not reach a response.", { cause });
    this.name = "ConnectionError";
    this.rootUrl = rootUrl;
    this.endpoint = endpoint;
    this.failure = failure;
  }
}

/** How long Dashboard admission waits for the Host before reporting a ConnectionError. */
const admissionBudgetSeconds = 30;

export type ApiClient = {
  rootUrl(): string;
  url(path: string): string;
  fetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response>;
};

type Connectivity = { retrying: Set<symbol>; listeners: Set<() => void> };
const connectivity = new WeakMap<ApiClient, Connectivity>();
function connectivityFor(api: ApiClient): Connectivity {
  let state = connectivity.get(api);
  if (state === undefined) {
    state = { retrying: new Set(), listeners: new Set() };
    connectivity.set(api, state);
  }
  return state;
}
export function subscribeApiConnectivity(api: ApiClient, listener: () => void): () => void {
  const state = connectivityFor(api);
  state.listeners.add(listener);
  return () => { state.listeners.delete(listener); };
}
export function apiIsReconnecting(api: ApiClient): boolean {
  return connectivityFor(api).retrying.size > 0;
}
function reportRetry(api: ApiClient, request: symbol, retrying: boolean): void {
  const state = connectivityFor(api);
  const before = state.retrying.size > 0;
  if (retrying) state.retrying.add(request); else state.retrying.delete(request);
  if (before !== (state.retrying.size > 0)) for (const listener of state.listeners) listener();
}
async function readRetryDelay(milliseconds: number, signal: AbortSignal): Promise<void> {
  signal.throwIfAborted();
  await new Promise<void>((resolve, reject) => {
    const abort = () => { clearTimeout(timer); signal.removeEventListener("abort", abort); reject(signal.reason); };
    const timer = setTimeout(() => { signal.removeEventListener("abort", abort); resolve(); }, milliseconds);
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) abort();
  });
}

export function requireApiClient(
  api: ApiClient | null,
  location: string,
): ApiClient {
  if (api === null) {
    throw new Error(`${location}: Backend connection is unavailable`);
  }
  return api;
}

/** Admission is held once per API root, so every client of one root shares one admitted session. */
type Admission = { revision: number; promise: Promise<void>; controller: AbortController; waiters: number };
const admissionStates = new Map<string, { admittedRevision: number | null; admission: Admission | null }>();
function admissionStateFor(root: string): { admittedRevision: number | null; admission: Admission | null } {
  let state = admissionStates.get(root);
  if (state === undefined) { state = { admittedRevision: null, admission: null }; admissionStates.set(root, state); }
  return state;
}

export function createApiClient(resolvedBaseUrl: string): ApiClient {
  const root = sanitizeBaseUrl(resolvedBaseUrl);
  const url = (path: string): string => {
    const normalizedPath = path.startsWith("/") ? path : `/${path}`;
    return `${root}${normalizedPath}`;
  };
  const state = admissionStateFor(root);
  const api: ApiClient = {
    rootUrl() {
      return root;
    },
    url,
    fetch(input, init) {
      return send(input, init, null);
    },
  };
  // A budgeted request is bounded by its own deadline as well as the caller's
  // signal. This loop is the one place that turns a transport failure into a
  // ConnectionError: an exhausted budget reports whether the Host refused the
  // last attempt or accepted it and never answered, never the engine's
  // TimeoutError.
  async function send(input: RequestInfo | URL, init: RequestInit | undefined, budgetSeconds: number | null): Promise<Response> {
    const resolvedInput = typeof input === "string" && !/^https?:\/\//.test(input) ? url(input) : input;
    const endpoint = resolvedInput instanceof Request ? resolvedInput.url : String(resolvedInput);
    if (new URL(endpoint).origin !== new URL(root).origin) {
      throw new Error("API requests must target the selected backend origin.");
    }
    const pathname = new URL(endpoint).pathname;
    const dashboard = pathname.startsWith("/ui-api/v1/");
    const revision = apiCredentialRevision();
    const requestMethod = (init?.method ?? (resolvedInput instanceof Request ? resolvedInput.method : "GET")).toUpperCase();
    const bootstrap = (pathname === "/ui-api/v1/auth/session" && ["GET", "POST"].includes(requestMethod))
      || (pathname === "/ui-api/v1/auth/pairing" && requestMethod === "POST")
      || (pathname.startsWith("/ui-api/v1/auth/pairing/") && requestMethod === "GET");
    const mutation = !["GET", "HEAD", "OPTIONS"].includes(requestMethod);
    if (dashboard && !bootstrap && (mutation || state.admittedRevision !== revision)) {
      if (state.admission === null || state.admission.revision !== revision || state.admission.controller.signal.aborted) {
        state.admission?.controller.abort();
        const controller = new AbortController();
        const pending = send("/ui-api/v1/auth/session", { signal: controller.signal }, admissionBudgetSeconds).then(() => {
          controller.signal.throwIfAborted();
          if (apiCredentialRevision() !== revision) throw new DOMException("Credentials changed during Dashboard admission.", "AbortError");
          state.admittedRevision = revision;
        });
        state.admission = { revision, promise: pending, controller, waiters: 0 };
        void pending.then(() => { if (state.admission?.promise === pending) state.admission = null; }, () => { if (state.admission?.promise === pending) state.admission = null; });
      }
      const joined = state.admission;
      joined.waiters += 1;
      try {
        await waitForAdmission(joined.promise, init?.signal ?? (resolvedInput instanceof Request ? resolvedInput.signal : undefined));
      } finally {
        joined.waiters -= 1;
        if (joined.waiters === 0) joined.controller.abort();
      }
      if (apiCredentialRevision() !== revision) throw new DOMException("Credentials changed during Dashboard admission.", "AbortError");
    }
    const credential = readApiCredential(root);
    const headers = new Headers(init?.headers ?? (resolvedInput instanceof Request ? resolvedInput.headers : undefined));
    if (dashboard) headers.set(dashboardContractHeader, dashboardContractIdentity);
    if (credential !== null) headers.set("Authorization", `Bearer ${credential}`);
    const callerSignal = init?.signal ?? (resolvedInput instanceof Request ? resolvedInput.signal : undefined);
    const budget = budgetSeconds === null ? null : { seconds: budgetSeconds, deadline: new AbortController() };
    const budgetTimer = budget === null ? null : setTimeout(() => { budget.deadline.abort(new DOMException("The request budget ran out.", "TimeoutError")); }, budget.seconds * 1000);
    // An exhausted budget, not the caller, ended the wait.
    const budgetExhausted = (): boolean => budget !== null && budget.deadline.signal.aborted && !callerSignal?.aborted;
    const signal = budget === null ? callerSignal : callerSignal == null ? budget.deadline.signal : AbortSignal.any([callerSignal, budget.deadline.signal]);
    const authenticatedInit = { ...init, headers, credentials: "same-origin" as const, ...(budget === null ? {} : { signal }) };
    const method = init?.method ?? (resolvedInput instanceof Request ? resolvedInput.method : "GET");
    // Replays belong only to cancellable reads. Mutations and HTTP refusals
    // retain their outcome; SSE reconnects at its own stream lifetime.
    const retryRead = signal !== undefined && signal !== null && method.toUpperCase() === "GET" && !headers.get("Accept")?.includes("text/event-stream");
    const request = Symbol();
    let delay = 1000;
    let response: Response;
    try {
      while (true) {
        signal?.throwIfAborted();
        try {
          response = await globalThis.fetch(resolvedInput, authenticatedInit);
          break;
        } catch (failure: unknown) {
          // A read the caller cancelled says nothing about the Host or the credential.
          const cancelled = signal?.aborted === true || ((failure instanceof Error || failure instanceof DOMException) && failure.name === "AbortError");
          if (!cancelled) state.admittedRevision = null;
          // The budget ran out with an attempt in flight: it was sent and never answered.
          if (budget !== null && budgetExhausted()) throw new ConnectionError(root, endpoint, { kind: "no-response", budgetSeconds: budget.seconds }, failure);
          if (signal?.aborted || ((failure instanceof Error || failure instanceof DOMException) && failure.name === "AbortError")) throw failure;
          const networkFailure = failure instanceof TypeError || (failure instanceof DOMException && failure.name === "NetworkError");
          if (!networkFailure || !retryRead || signal === undefined || signal === null) throw new ConnectionError(root, endpoint, { kind: "unreachable" }, failure);
          reportRetry(api, request, true);
          try {
            await readRetryDelay(delay, signal);
          } catch (reason: unknown) {
            // The budget ran out while backing off from a refusal.
            if (budgetExhausted()) throw new ConnectionError(root, endpoint, { kind: "unreachable" }, failure);
            throw reason;
          }
          delay = Math.min(30_000, delay * 2);
        }
      }
    } finally {
      if (budgetTimer !== null) clearTimeout(budgetTimer);
      reportRetry(api, request, false);
    }
    if (response.ok) {
      if (dashboard) {
        if (response.headers.get(dashboardContractHeader) !== dashboardContractIdentity) { state.admittedRevision = null; return rejectContractResponse(response); }
      }
      return response;
    }
    if (dashboard && response.status !== 401 && response.headers.has(dashboardContractHeader) && response.headers.get(dashboardContractHeader) !== dashboardContractIdentity) { state.admittedRevision = null; return rejectContractResponse(response); }
    if (response.status === 401 && credential !== null && readApiCredential(root) === credential) {
      setApiCredential(root, null);
    }
    if (response.status === 401 && credential === null && hasApiAuthentication(root)) {
      setBrowserSession(root, false);
    }
    throw await apiErrorFromResponse(response, {
      method: init?.method ?? (resolvedInput instanceof Request ? resolvedInput.method : "GET"),
      url: resolvedInput instanceof Request ? resolvedInput.url : String(resolvedInput),
    });
  }
  return api;
}

export function createUnavailableApiClient(reason: string): ApiClient {
  const unavailable = (): never => {
    throw new Error(`createUnavailableApiClient: ${reason}`);
  };
  return {
    rootUrl() {
      return "";
    },
    url() {
      return unavailable();
    },
    async fetch() {
      return unavailable();
    },
  };
}

export type ClientRegistry = {
  clientFor(apiBaseUrl: string): ApiClient;
};

export function createClientRegistry(mode: ClientHostKind): ClientRegistry {
  const cache = new Map<string, ApiClient>();
  return {
    clientFor(apiBaseUrl: string) {
      const root = resolveBaseUrl(mode, apiBaseUrl);
      const existing = cache.get(root);
      if (existing) {
        return existing;
      }
      const client = createApiClient(root);
      cache.set(root, client);
      return client;
    },
  };
}
