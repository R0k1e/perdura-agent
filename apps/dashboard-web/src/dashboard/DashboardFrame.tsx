import { Grid } from "@/primitives/StyleUtilities";

// The single iframe and Bridge renderer. Its caller supplies the actual
// connection client and the Context/Run owner carried by the descriptor.

import { useEffect, useMemo, useRef, useState, type ReactElement } from "react";
import type { ContextTarget } from "@/app/contextTarget";
import type { ApiClient } from "@/infra/platform/apiClient";
import { bridgePortsCall } from "@/generated/bridge/client";
import { BridgePortsCallBody } from "@/generated/bridge/schemas";
import type {
  DashboardBridgeSpecView,
} from "@/generated/ui/schemas";
import { createPlatformRuntime } from "@/infra/platform/runtime";
import { t } from "@/infra/i18n/t";
import { failureDiagnosticText } from "@/infra/platform/failurePresentation";
import { ApiError } from "@/infra/platform/apiError";
import { useModalFrameEvents } from "@/primitives/dialog/useModalFrameEvents";
const FRAME_CLASS = "dashboard-frame";
const FRAME_SANDBOX = "allow-scripts allow-same-origin allow-forms";

type FrameStatus = "loading" | "ready" | "error";

type BridgePortCall = {
  type: "perdura.port.call";
  id: string;
  port: string;
  payload: unknown;
};

function isBridgePortCall(value: unknown): value is BridgePortCall {
  if (typeof value !== "object" || value === null) {
    return false;
  }
  const record = value as Record<string, unknown>;
  return (
    record.type === "perdura.port.call" &&
    typeof record.id === "string" &&
    typeof record.port === "string"
  );
}

function externalUrl(value: unknown): string | null {
  if (typeof value !== "object" || value === null) {
    return null;
  }
  const record = value as Record<string, unknown>;
  if (record.type !== "perdura.open-external" || typeof record.url !== "string") {
    return null;
  }
  try {
    const url = new URL(record.url);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

export function DashboardFrame({
  api,
  target,
  dashboardId,
  pluginName,
  contentRevision,
  src,
  title,
  bridge,
  unavailable,
  callPort,
}: {
  api: ApiClient;
  target: ContextTarget | null;
  dashboardId: string;
  pluginName: string;
  contentRevision: number;
  src: string;
  title: string;
  bridge: (Omit<DashboardBridgeSpecView, "token"> & { token?: string }) | null;
  callPort?: (port: string, payload: unknown) => Promise<unknown>;
  unavailable: Readonly<{ reason: string }> | null;
}): ReactElement {
  const missingOwner = bridge !== null && target === null;
  const activeBridge = missingOwner ? null : bridge;
  const ownPage = bridge?.own_page === true;
  const [status, setStatus] = useState<FrameStatus>("loading");
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const iframeOrigin = useMemo(
    () => new URL(src, api.url("/")).origin,
    [api, src],
  );
  const messageOrigin = ownPage ? "null" : iframeOrigin;
  const replyOrigin = ownPage ? "*" : iframeOrigin;
  useModalFrameEvents(iframeRef, messageOrigin);
  useEffect(() => {
    // The sandboxed frame cannot open windows; it asks its owner to.
    const receive = (event: MessageEvent<unknown>) => {
      const frameWindow = iframeRef.current?.contentWindow;
      if (frameWindow === null || frameWindow === undefined || event.source !== frameWindow) {
        return;
      }
      if (ownPage && (event.origin !== messageOrigin || !navigator.userActivation.isActive)) {
        return;
      }
      const url = externalUrl(event.data);
      if (url !== null) {
        createPlatformRuntime().openExternal(url);
      }
    };
    window.addEventListener("message", receive);
    return () => window.removeEventListener("message", receive);
  }, [messageOrigin, ownPage]);
  const iframeSrc = useMemo(() => {
    const iframeUrl = new URL(src, api.url("/"));
    iframeUrl.searchParams.set("_perdura_rev", String(contentRevision));
    return iframeUrl.toString();
  }, [api, contentRevision, src]);
  const bridgeContext = useMemo(
    () => ({
      context_id: target?.contextId ?? null,
      inference_id: target?.inferenceId ?? null,
      ui_id: dashboardId,
      plugin_name: pluginName,
    }),
    [
      dashboardId,
      pluginName,
      target,
    ],
  );

  useEffect(() => {
    if (unavailable !== null) {
      setStatus("error");
      return () => undefined;
    }
    setStatus("loading");
    return () => undefined;
  }, [iframeSrc, unavailable]);

  useEffect(() => {
    if (activeBridge === null) {
      return () => undefined;
    }
    const iframe = iframeRef.current;
    if (iframe?.contentWindow === null || iframe?.contentWindow === undefined) {
      return () => undefined;
    }
    const boundBridge = activeBridge;
    const iframeWindow = iframe.contentWindow;

    const handleMessage = (event: MessageEvent) => {
      if (event.origin !== messageOrigin) {
        return;
      }
      if (event.source !== iframeWindow) {
        return;
      }
      const data = event.data;
      if (isBridgePortCall(data)) {
        void handleApiCall(data);
        return;
      }
      if (
        ownPage ||
        typeof data !== "object" ||
        data === null ||
        data["type"] !== "perdura.context.get"
      ) {
        return;
      }
      iframeWindow.postMessage(
        {
          type: "perdura.context.value",
          bridge_version: boundBridge.bridge_version,
          context: bridgeContext,
        },
        replyOrigin,
      );
    };
    async function handleApiCall(call: BridgePortCall): Promise<void> {
      if (!boundBridge.ports.includes(call.port)) {
        iframeWindow.postMessage(
          {
            type: "perdura.port.result",
            id: call.id,
            ok: false,
            error: `Plugin port is not granted: ${call.port}`,
          },
          replyOrigin,
        );
        return;
      }
      try {
        const payload = BridgePortsCallBody.parse(call.payload ?? {});
        const result = callPort === undefined
          ? await callBridgePort(boundBridge.token, call.port, payload)
          : await callPort(call.port, payload);
        iframeWindow.postMessage(
          {
            type: "perdura.port.result",
            id: call.id,
            ok: true,
            result,
            error: "",
          },
          replyOrigin,
        );
      } catch (error) {
        const problem = error instanceof ApiError && error.failure.kind === "problem"
          ? error.failure.problem
          : undefined;
        const detail = problem?.detail;
        const appProblem = detail && typeof detail === "object" && "app_port_problem" in detail
          ? detail.app_port_problem
          : problem;
        iframeWindow.postMessage(
          {
            type: "perdura.port.result",
            id: call.id,
            ok: false,
            error: failureDiagnosticText(error),
            problem: appProblem,
          },
          replyOrigin,
        );
      }
    }
    function callBridgePort(token: string | undefined, port: string, payload: ReturnType<typeof BridgePortsCallBody.parse>) {
      if (token === undefined) throw new Error("Plugin Bridge binding is missing");
      return bridgePortsCall(encodeURIComponent(token), encodeURIComponent(port), payload, undefined, api.fetch);
    }
    window.addEventListener("message", handleMessage);
    return () => window.removeEventListener("message", handleMessage);
  }, [api, activeBridge, bridgeContext, callPort, messageOrigin, ownPage, replyOrigin]);

  useEffect(() => {
    if (activeBridge === null || status !== "ready") {
      return;
    }
    const iframe = iframeRef.current;
    if (iframe?.contentWindow === null || iframe?.contentWindow === undefined) {
      return;
    }
    iframe.contentWindow.postMessage(
      ownPage ? { type: "perdura.bridge.context" } : {
        type: "perdura.bridge.context",
        bridge_version: activeBridge.bridge_version,
        context_port: activeBridge.context_port,
        ports: activeBridge.ports,
        context: bridgeContext,
      },
      replyOrigin,
    );
  }, [activeBridge, bridgeContext, ownPage, replyOrigin, status]);

  if (status === "error" || missingOwner) {
    return (
      <Grid columns="single" gap="tight" className="dashboard-frame-fallback" role="status">
        <strong>{t("app.dashboardFrame.unavailableTitle")}</strong>
        <span>{missingOwner ? t("app.dashboardFrame.contextOwnerRequired") : unavailable?.reason ?? t("app.dashboardFrame.unavailableDefaultReason")}</span>
      </Grid>
    );
  }
  return (
    <iframe
      key={JSON.stringify([target?.connectionId ?? null, target?.contextId ?? null, target?.inferenceId ?? null, dashboardId, contentRevision])}
      ref={iframeRef}
      className={FRAME_CLASS}
      title={title}
      src={iframeSrc}
      sandbox={ownPage ? "allow-scripts" : FRAME_SANDBOX}
      referrerPolicy={ownPage ? "no-referrer" : undefined}
      onLoad={() => setStatus("ready")}
    />
  );
}
