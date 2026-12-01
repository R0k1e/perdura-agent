import type { PropsWithChildren } from "react";
import { createContext, useContext, useMemo, useState } from "react";
import type { ClientRegistry } from "@/infra/platform/apiClient";
import type { PlatformRuntime } from "@/infra/platform/runtime";
import { desktopRuntimeOrigin, type DesktopRuntimeStatus } from "@/infra/platform/desktopRuntime";
import { useDesktopRuntimeStatus } from "./useDesktopRuntimeStatus";
import {
  addRemoteConnection as addRemoteConnectionToBook,
  findActiveConnection,
  loadClientConnectionBook,
  persistClientConnectionBook,
  removeConnection as removeConnectionFromBook,
  setActiveConnection as setActiveConnectionInBook,
  type ConnectionBook,
  type ConnectionEntry,
  ClientConnectionKind,
} from "@/infra/platform/connectionBook";
import {
  defaultLocalHostLabel,
  validateClientConnectionCandidate,
} from "./clientConnectionReadModel";

type ClientConnectionStateValue = {
  connectionBook: ConnectionBook;
  activeConnection: ConnectionEntry | null;
  localHostLabel: string;
  desktopRuntimeStatus: DesktopRuntimeStatus;
  setActiveConnection: (id: string) => void;
  addRemoteConnection: (origin: string) => Promise<void>;
  removeConnection: (id: string) => void;
};

const ClientConnectionStateContext =
  createContext<ClientConnectionStateValue | null>(null);

export function ClientConnectionStateProvider({
  children,
  clientRegistry,
  runtime,
}: PropsWithChildren<{ clientRegistry: ClientRegistry; runtime: PlatformRuntime }>) {
  // The stored book is the whole startup state: nothing is read from a Host
  // here, since this provider sits outside the sign-in gate.
  const [connectionBook, setConnectionBook] = useState<ConnectionBook>(() =>
    loadClientConnectionBook(runtime.mode),
  );
  const [localHostLabel, setLocalHostLabel] = useState(defaultLocalHostLabel());
  const desktopRuntimeStatus = useDesktopRuntimeStatus(runtime.mode === "desktop-app");
  const localOrigin = runtime.mode === "desktop-app" ? desktopRuntimeOrigin() : "";

  const value = useMemo<ClientConnectionStateValue>(() => {
    const resolvedBook = runtime.mode === "desktop-app" ? {
      ...connectionBook,
      entries: connectionBook.entries.map((entry) => entry.kind === ClientConnectionKind.Local
        ? { ...entry, apiBaseUrl: localOrigin }
        : entry),
    } : connectionBook;
    return {
      connectionBook: resolvedBook,
      activeConnection: findActiveConnection(resolvedBook),
      localHostLabel,
      desktopRuntimeStatus,
      setActiveConnection(id) {
        setConnectionBook((currentBook) => {
          const nextBook = setActiveConnectionInBook(currentBook, id);
          persistClientConnectionBook(runtime.mode, nextBook);
          return nextBook;
        });
      },
      async addRemoteConnection(origin) {
        const candidateBook = addRemoteConnectionToBook(connectionBook, origin);
        const candidate = findActiveConnection(candidateBook);
        if (candidate === null) {
          throw new Error(
            "addRemoteConnection: location=clientConnectionState; reason=candidate operation produced no active connection; context=remote backend validation",
          );
        }
        const validatedState = await validateClientConnectionCandidate(
          clientRegistry,
          runtime,
          candidateBook,
        );
        setConnectionBook((currentBook) => {
          const committedBook = addRemoteConnectionToBook(
            currentBook,
            origin,
            () => candidate.id,
          );
          persistClientConnectionBook(runtime.mode, committedBook);
          return committedBook;
        });
        setLocalHostLabel(validatedState.localHostLabel);
      },
      removeConnection(id) {
        setConnectionBook((currentBook) => {
          const nextBook = removeConnectionFromBook(currentBook, id);
          persistClientConnectionBook(runtime.mode, nextBook);
          return nextBook;
        });
      },
    };
  }, [clientRegistry, connectionBook, desktopRuntimeStatus, localHostLabel, localOrigin, runtime]);

  return (
    <ClientConnectionStateContext.Provider value={value}>
      {children}
    </ClientConnectionStateContext.Provider>
  );
}

export function useClientConnectionState(): ClientConnectionStateValue {
  const value = useContext(ClientConnectionStateContext);
  if (value === null) {
    throw new Error("Backend connection state is not available outside its provider.");
  }
  return value;
}
