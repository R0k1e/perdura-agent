import { Grid, Row } from "@/primitives/StyleUtilities";
import { ProductBrand } from "@/primitives/ProductWordmark";
import { useApiReconnecting } from "./useApiReconnecting";
import { useEffect, useRef, useState, useSyncExternalStore, type PropsWithChildren } from "react";
import type { ClientHostKind } from "./env";
import { DashboardPairingPending } from "@/generated/ui/schemas";
import { forgetPairing, rememberedPairing, rememberPairing } from "./pairingProgress";
import type { ApiClient } from "@/infra/platform/apiClient";
import { ApiError } from "@/infra/platform/apiError";
import { apiCredentialRevision, hasApiAuthentication, setApiCredential, setBrowserSession, subscribeApiCredentials } from "@/infra/platform/apiCredentials";
import { readDesktopApiToken, desktopRuntimeOrigin } from "@/infra/platform/desktopRuntime";
import {
  dashboardAuthenticationBeginPairing,
  dashboardAuthenticationExchangeCode,
  dashboardAuthenticationSession,
} from "@/generated/ui/client";
import { t } from "@/infra/i18n/t";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { Button } from "@/primitives/Button";
import { CodeBlock } from "@/primitives/CodeBlock";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { useDesktopRuntimeStatus } from "./useDesktopRuntimeStatus";

function isLoopbackHostname(hostname: string): boolean {
  return hostname === "127.0.0.1" || hostname === "localhost";
}

class PairingExpiredError extends Error {}

type CredentialCheck = { key: string } & (
  | { kind: "pairing"; pending: DashboardPairingPending }
  | { kind: "failed"; error: unknown }
);

type BrowserAttempt = {
  promise: Promise<void>;
  controller: AbortController;
  pending: DashboardPairingPending | null;
  listeners: Set<(pending: DashboardPairingPending | null) => void>;
};

async function pairingDelay(milliseconds: number, signal: AbortSignal): Promise<void> {
  await new Promise<void>((resolve, reject) => {
    const finish = () => { signal.removeEventListener("abort", abort); resolve(); };
    const timer = window.setTimeout(finish, milliseconds);
    const abort = () => { window.clearTimeout(timer); signal.removeEventListener("abort", abort); reject(signal.reason); };
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) abort();
  });
}

async function waitForPairing(api: ApiClient, pending: DashboardPairingPending, signal: AbortSignal): Promise<void> {
  const expiry = new AbortController();
  const timer = window.setTimeout(() => expiry.abort(), Math.ceil(pending.expires_in_seconds * 1000));
  const lifetime = AbortSignal.any([signal, expiry.signal]);
  try {
    while (!lifetime.aborted) {
      const response = await api.fetch(`/ui-api/v1/auth/pairing/${pending.pairing_id}`, { signal: lifetime });
      if (response.status === 204) return;
      DashboardPairingPending.parse(await response.json());
      await pairingDelay(1000, lifetime);
    }
    lifetime.throwIfAborted();
  } catch (error) {
    if (expiry.signal.aborted) throw new PairingExpiredError();
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

async function finishPairing(api: ApiClient, pending: DashboardPairingPending, signal: AbortSignal): Promise<void> {
  try {
    await waitForPairing(api, pending, signal);
    forgetPairing();
  } catch (error) {
    // A closed page keeps the request; one the computer refused or let lapse is over.
    if (error instanceof PairingExpiredError || (error instanceof ApiError && error.status === 401)) forgetPairing();
    throw error;
  }
}

async function connectBrowser(api: ApiClient, handoff: string, signal: AbortSignal, report: (pending: DashboardPairingPending) => void): Promise<void> {
  if (api.rootUrl() === window.location.origin) {
    const code = new URLSearchParams(handoff.slice(1)).get("code");
    if (code !== null) {
      window.history.replaceState(window.history.state, "", `${window.location.pathname}${window.location.search}`);
      const intent = createMutationIntent({ code });
      if (isLoopbackHostname(window.location.hostname)) {
        await dashboardAuthenticationExchangeCode({ code: intent.code }, { ...mutationRequestOptions(intent), signal }, api.fetch);
      } else {
        const pending = await dashboardAuthenticationBeginPairing(
          { code: intent.code },
          { ...mutationRequestOptions(intent), signal },
          api.fetch,
        );
        rememberPairing(api.rootUrl(), pending);
        report(pending);
        await finishPairing(api, pending, signal);
      }
    } else if (!isLoopbackHostname(window.location.hostname)) {
      // The link's fragment was spent by the first load; a reload or a restored
      // tab resumes the request this tab already made.
      const resumed = rememberedPairing(api.rootUrl());
      if (resumed !== null) {
        report(resumed);
        await finishPairing(api, resumed, signal);
      }
    }
  }
  await dashboardAuthenticationSession({ signal }, api.fetch);
}

function ApiSignInScreen({ children }: PropsWithChildren) {
  return (
    <Grid columns="implicit" className="runtime-boot-screen api-sign-in-screen">
      <ProductBrand className="api-sign-in-wordmark" />
      {children}
    </Grid>
  );
}

export function ApiCredentialGate({ api, mode, enabled, children }: PropsWithChildren<{ api: ApiClient; mode: ClientHostKind; enabled: boolean }>) {
  useSyncExternalStore(subscribeApiCredentials, apiCredentialRevision);
  const origin = enabled ? api.rootUrl() : "";
  const authenticated = hasApiAuthentication(origin);
  const reconnecting = useApiReconnecting(api);
  const [handoff, setHandoff] = useState(window.location.hash);
  const attempts = useRef(new Map<string, BrowserAttempt>());
  const [check, setCheck] = useState<CredentialCheck | null>(null);
  const [retry, setRetry] = useState(0);
  const nativeLocal = mode === "desktop-app" && origin === desktopRuntimeOrigin();
  const desktopStatus = useDesktopRuntimeStatus(nativeLocal);
  const runtimeStopped = nativeLocal && (desktopStatus.refusal !== null || desktopStatus.exit !== null);
  const browserHandoff = mode === "web-browser" && new URLSearchParams(handoff.slice(1)).has("code");
  const attemptKey = JSON.stringify([origin, browserHandoff ? handoff : "", retry]);

  useEffect(() => {
    const receiveHandoff = () => { setHandoff(window.location.hash); };
    window.addEventListener("hashchange", receiveHandoff);
    return () => { window.removeEventListener("hashchange", receiveHandoff); };
  }, []);

  useEffect(() => {
    if (origin === "" || runtimeStopped || (authenticated && !browserHandoff)) return;
    let disposed = false;
    const existing = attempts.current.get(attemptKey);
    if (existing === undefined && !nativeLocal && mode !== "web-browser") return;
    let attempt = existing;
    if (attempt === undefined) {
      const controller = new AbortController();
      const listeners = new Set<(pending: DashboardPairingPending | null) => void>();
      const created: BrowserAttempt = { controller, listeners, pending: null, promise: Promise.resolve() };
      created.promise = nativeLocal
        ? readDesktopApiToken().then((token) => { setApiCredential(origin, token); })
        : connectBrowser(api, handoff, controller.signal, (pending) => {
          created.pending = pending;
          for (const listener of listeners) listener(pending);
        }).then(() => { setBrowserSession(origin, true); });
      attempts.current.set(attemptKey, created);
      attempt = created;
    }
    const observed = attempt;
    const report = (pending: DashboardPairingPending | null) => {
      if (!disposed) setCheck(pending === null ? null : { key: attemptKey, kind: "pairing", pending });
    };
    observed.listeners.add(report);
    report(observed.pending);
    void observed.promise.catch((error: unknown) => {
      if (!disposed) setCheck({ key: attemptKey, kind: "failed", error });
    });
    return () => {
      disposed = true;
      observed.listeners.delete(report);
      queueMicrotask(() => {
        if (observed.listeners.size === 0) {
          observed.controller.abort();
          attempts.current.delete(attemptKey);
        }
      });
    };
  }, [api, attemptKey, authenticated, browserHandoff, handoff, mode, nativeLocal, origin, runtimeStopped]);

  if (runtimeStopped || origin === "" || authenticated) return <>{children}</>;

  const currentCheck = check?.key === attemptKey ? check : null;
  const canCheck = nativeLocal || mode === "web-browser";
  const retryCheck = () => { setHandoff(window.location.hash); setRetry(value => value + 1); };

  if (reconnecting || (canCheck && currentCheck?.kind !== "failed")) {
    return (
      <ApiSignInScreen>
        <Grid columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card api-sign-in-status">
          {reconnecting ? <LoadingIndicator showLabel label={t("app.apiCredential.reconnecting")} />
            : currentCheck?.kind === "pairing" ? <><p role="status">{t("app.apiCredential.pairingWait")}</p><code className="pairing-code">{currentCheck.pending.display_code}</code></>
            : <LoadingIndicator showLabel label={t("app.apiCredential.connecting")} />}
        </Grid>
      </ApiSignInScreen>
    );
  }

  const error = currentCheck?.kind === "failed" ? currentCheck.error : null;
  const expired = error instanceof PairingExpiredError;
  const unauthorized = error instanceof ApiError && error.status === 401;
  if (mode === "web-browser" && !expired && !unauthorized) {
    return (
      <ApiSignInScreen>
        <Grid as="article" columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card api-sign-in-card">
          <h1>{t("app.apiCredential.reconnectTitle")}</h1>
          <FailureNote failure={error} />
          <Row gap="normal" wrap="wrap" className="api-sign-in-actions">
            <Button variant="primary" onClick={retryCheck}>{t("plugins.catalog.retry")}</Button>
          </Row>
        </Grid>
      </ApiSignInScreen>
    );
  }

  return (
    <ApiSignInScreen>
      <Grid as="article" columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card api-sign-in-card" aria-labelledby="api-sign-in-title">
        <header>
          <h1 id="api-sign-in-title">{t(nativeLocal ? "app.apiCredential.reconnectTitle" : "app.apiCredential.signInTitle")}</h1>
          <p role="status">{t(nativeLocal ? "app.apiCredential.reconnectHint" : expired ? "app.apiCredential.pairingExpired" : isLoopbackHostname(window.location.hostname) ? "app.apiCredential.signInHint" : "app.apiCredential.pairingDenied")}</p>
        </header>
        <FailureNote failure={expired || unauthorized ? null : error} />
        {canCheck ? <Row gap="normal" wrap="wrap" className="api-sign-in-actions"><Button variant="primary" onClick={retryCheck}>{t(nativeLocal ? "app.apiCredential.reconnect" : "app.apiCredential.checkSignIn")}</Button></Row> : null}
        {nativeLocal ? null : <details className="api-sign-in-instructions"><summary>{t("app.apiCredential.signInInstructions")}</summary><p>{t("app.apiCredential.commandHint")}</p><CodeBlock code="perdura dashboard" language="bash" /><p>{t("app.apiCredential.commandResult")}</p></details>}
      </Grid>
    </ApiSignInScreen>
  );
}
