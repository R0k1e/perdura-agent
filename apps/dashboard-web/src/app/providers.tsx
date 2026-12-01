import { QueryClientProvider } from "@tanstack/react-query";
import type { PropsWithChildren } from "react";
import { createContext, useContext, useMemo } from "react";
import {
  ClientConnectionStateProvider,
  useClientConnectionState,
} from "./clientConnectionState";
import { WorkspaceShellStoreProvider } from "./workspaceShellStore";
import { TooltipLayer } from "@/primitives/TooltipLayer";
import { NativeProjectionReconciler } from "./NativeProjectionReconciler";
import { PreferredTimeZoneSync } from "@/app/PreferredTimeZoneSync";
import {
  createUnavailableApiClient,
  type ApiClient,
  type ClientRegistry,
} from "@/infra/platform/apiClient";
import { getRuntimeServices } from "./runtimeServices";
import type { PlatformRuntime } from "@/infra/platform/runtime";
import { LocaleProvider } from "@/infra/i18n/LocaleProvider";
import { NativeConnectionDeepLinkGate } from "./NativeConnectionDeepLinkGate";
import { ApiCredentialGate } from "./ApiCredentialGate";
import { PairingApprovalDialog } from "./PairingApprovalDialog";

type AppServices = {
  runtime: PlatformRuntime;
  // The client of the active connection. Use for calls that target "the current backend".
  api: ApiClient;
  // Resolve the client of any connection by its configured apiBaseUrl. Use for federated
  // queries (one per connection) and for routing per-job calls to the job's own backend.
  clientFor: (apiBaseUrl: string) => ApiClient;
};

const ServicesContext = createContext<AppServices | null>(null);
const runtimeServices = getRuntimeServices();

export function AppProviders({ children }: PropsWithChildren) {
  return (
    <LocaleProvider>
      <ClientConnectionStateProvider
        clientRegistry={runtimeServices.clientRegistry}
        runtime={runtimeServices.runtime}
      >
        <WorkspaceShellStoreProvider>
            <ConnectedProviders
              clientRegistry={runtimeServices.clientRegistry}
              queryClient={runtimeServices.queryClient}
              runtime={runtimeServices.runtime}
            >
              {children}
            </ConnectedProviders>
        </WorkspaceShellStoreProvider>
      </ClientConnectionStateProvider>
    </LocaleProvider>
  );
}

function ConnectedProviders({
  children,
  clientRegistry,
  queryClient,
  runtime,
}: PropsWithChildren<{
  clientRegistry: ClientRegistry;
  queryClient: ReturnType<typeof getRuntimeServices>["queryClient"];
  runtime: PlatformRuntime;
}>) {
  const { activeConnection } = useClientConnectionState();
  const activeBaseUrl = activeConnection?.apiBaseUrl ?? "";
  const connectionConfigured =
    runtime.mode !== "mobile-app" || activeBaseUrl.trim().length > 0;
  const api = useMemo(
    () =>
      connectionConfigured
        ? clientRegistry.clientFor(activeBaseUrl)
        : createUnavailableApiClient(
            "mobile-app requires an onboarded Tailscale Serve origin",
          ),
    [clientRegistry, activeBaseUrl, connectionConfigured],
  );

  const services: AppServices = {
    api,
    clientFor: (apiBaseUrl: string) => clientRegistry.clientFor(apiBaseUrl),
    runtime,
  };

  return (
    <ServicesContext.Provider value={services}>
      <NativeConnectionDeepLinkGate mode={runtime.mode}>
        <QueryClientProvider client={queryClient}>
          <ApiCredentialGate api={api} mode={runtime.mode} enabled={connectionConfigured}>
          <NativeProjectionReconciler enabled={connectionConfigured}>{connectionConfigured ? <><PreferredTimeZoneSync /><PairingApprovalDialog /></> : null}{children}</NativeProjectionReconciler>
          <TooltipLayer />
          </ApiCredentialGate>
        </QueryClientProvider>
      </NativeConnectionDeepLinkGate>
    </ServicesContext.Provider>
  );
}

export function useAppServices(): AppServices {
  const services = useContext(ServicesContext);
  if (services === null) {
    throw new Error("App services are not available outside AppProviders.");
  }
  return services;
}
