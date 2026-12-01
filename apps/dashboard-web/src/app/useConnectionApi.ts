import { useClientConnectionState } from "./clientConnectionState";
import { useAppServices } from "./providers";

export function useConnectionApi(connectionId: string | null) {
  const { clientFor } = useAppServices();
  const { activeConnection, connectionBook } = useClientConnectionState();
  const connection = connectionId === null ? activeConnection : connectionBook.entries.find((entry) => entry.id === connectionId) ?? null;
  return {
    connectionId: connection?.id ?? null,
    connectionLabel: connection?.label ?? null,
    api: connection === null ? null : clientFor(connection.apiBaseUrl),
  };
}
