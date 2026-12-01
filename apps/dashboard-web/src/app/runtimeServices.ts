import {
  createClientRegistry,
  createUnavailableApiClient,
  type ApiClient,
} from "@/infra/platform/apiClient";
import { createPlatformRuntime } from "@/infra/platform/runtime";
import { loadClientConnectionBook, type ConnectionEntry } from "@/infra/platform/connectionBook";
import { createQueryClient } from "@/infra/query/client";
import { readActiveClientConnection } from "./clientConnectionReadModel";

const runtime = createPlatformRuntime();
const clientRegistry = createClientRegistry(runtime.mode);
const queryClient = createQueryClient();

export function getRuntimeServices() {
  return {
    clientRegistry,
    queryClient,
    runtime,
  };
}

async function readActiveConnectionState(): Promise<ConnectionEntry | null> {
  return readActiveClientConnection(
    clientRegistry,
    runtime,
    loadClientConnectionBook(runtime.mode),
  );
}

export async function getActiveClient(): Promise<ApiClient> {
  const active = await readActiveConnectionState();
  if (active === null) {
    return createUnavailableApiClient(
      "native client requires an onboarded backend",
    );
  }
  return clientRegistry.clientFor(active.apiBaseUrl);
}

export async function getActiveConnection(): Promise<ConnectionEntry | null> {
  return readActiveConnectionState();
}
