import {
  checkHealthUiApiV1HealthCheckPost,
  readBackendSectionEndpointUiApiV1BackendSectionGet,
} from "@/generated/ui/client";
import type { ClientRegistry } from "@/infra/platform/apiClient";
import {
  findActiveConnection,
  urlHostLabel,
  type ConnectionBook,
  type ConnectionEntry,
} from "@/infra/platform/connectionBook";
import type { BackendSectionView } from "@/generated/ui/schemas";
import type { PlatformRuntime } from "@/infra/platform/runtime";

type BackendConnectionReadModel = {
  connectionBook: ConnectionBook;
  localHostLabel: string;
};

const FALLBACK_LOCAL_HOST_LABEL = "127.0.0.1";

function localHostLabelFromSection(section: BackendSectionView): string {
  const remoteHost = urlHostLabel(section.access.remote_url ?? "");
  if (remoteHost !== null) {
    return remoteHost;
  }
  const localHost = urlHostLabel(section.access.local_url);
  if (localHost !== null) {
    return localHost;
  }
  return FALLBACK_LOCAL_HOST_LABEL;
}

export async function validateClientConnectionCandidate(
  clientRegistry: ClientRegistry,
  runtime: PlatformRuntime,
  connectionBook: ConnectionBook,
): Promise<BackendConnectionReadModel> {
  const active = findActiveConnection(connectionBook);
  if (active === null) {
    throw new Error(
      "validateClientConnectionCandidate: location=clientConnectionReadModel; reason=no active connection; context=remote backend validation",
    );
  }
  const candidateApi = clientRegistry.clientFor(active.apiBaseUrl);
  const healthReport = await checkHealthUiApiV1HealthCheckPost(
    { profile: "startup" },
    {},
    candidateApi.fetch,
  );
  if (healthReport.status !== "ok") {
    const failingChecks = healthReport.items
      .filter((item) => item.status !== "ok")
      .map((item) => item.id)
      .join(",");
    throw new Error(
      `validateClientConnectionCandidate: location=clientConnectionReadModel; reason=startup health status is ${healthReport.status}; context=connection=${active.apiBaseUrl}, failing_checks=${failingChecks || "none"}`,
    );
  }
  return readClientConnectionStateModel(clientRegistry, runtime, connectionBook);
}

export function defaultLocalHostLabel(): string {
  return FALLBACK_LOCAL_HOST_LABEL;
}

export async function readClientConnectionStateModel(
  clientRegistry: ClientRegistry,
  runtime: PlatformRuntime,
  connectionBook: ConnectionBook,
): Promise<BackendConnectionReadModel> {
  const active = findActiveConnection(connectionBook);
  const hostApi = clientRegistry.clientFor(active?.apiBaseUrl ?? "");
  const section = await readBackendSectionEndpointUiApiV1BackendSectionGet(
    { surface_kind: runtime.mode },
    {},
    hostApi.fetch,
  );
  return {
    connectionBook,
    localHostLabel: localHostLabelFromSection(section),
  };
}

export async function readActiveClientConnection(
  clientRegistry: ClientRegistry,
  runtime: PlatformRuntime,
  connectionBook: ConnectionBook,
): Promise<ConnectionEntry | null> {
  if (findActiveConnection(connectionBook) === null) {
    return null;
  }
  const state = await readClientConnectionStateModel(clientRegistry, runtime, connectionBook);
  return findActiveConnection(state.connectionBook);
}
