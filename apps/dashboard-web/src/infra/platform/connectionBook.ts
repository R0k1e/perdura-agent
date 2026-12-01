import { z } from "zod";
import type { ClientHostKind } from "@/app/env";

export enum ClientConnectionKind {
  Local = "local",
  Remote = "remote",
}

export type ConnectionEntry = {
  id: string;
  kind: ClientConnectionKind;
  label: string;
  apiBaseUrl: string;
};

export type ConnectionBook = {
  entries: ConnectionEntry[];
  activeId: string | null;
};

const CONNECTION_BOOK_STORAGE_KEY = "perdura.client.connections";

type IdFactory = () => string;

const persistedConnectionBookSchema = z.object({
  activeId: z.string().nullable(),
  entries: z.array(
    z.object({
      id: z.string().min(1),
      kind: z.enum(ClientConnectionKind),
      label: z.string().min(1),
      apiBaseUrl: z.string(),
    }),
  ),
});

export function urlHostLabel(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (trimmed.length === 0) {
    return null;
  }
  try {
    const host = new URL(trimmed).hostname;
    return host.length > 0 ? host : null;
  } catch {
    return null;
  }
}

export function connectionLabel(apiBaseUrl: string): string {
  const host = urlHostLabel(apiBaseUrl);
  if (host === null) {
    throw new Error(
      `connectionLabel: location=connectionBook; reason=invalid API origin ${JSON.stringify(apiBaseUrl)}; context=remote connection label`,
    );
  }
  const port = new URL(apiBaseUrl).port;
  return port.length === 0 ? host : `${host}:${port}`;
}

function localConnectionBook(): ConnectionBook {
  return {
    entries: [
      {
        id: "local",
        kind: ClientConnectionKind.Local,
        label: "local",
        apiBaseUrl: "",
      },
    ],
    activeId: "local",
  };
}

export function emptyRemoteConnectionBook(): ConnectionBook {
  return { entries: [], activeId: null };
}

export function normalizeConnectionOrigin(rawOrigin: string): string {
  const trimmed = rawOrigin.trim();
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(
      `normalizeConnectionOrigin: location=connectionBook; reason=invalid HTTPS URL ${JSON.stringify(trimmed)}; context=remote backend candidate`,
    );
  }
  if (parsed.protocol !== "https:") {
    throw new Error(
      `normalizeConnectionOrigin: location=connectionBook; reason=remote connections require HTTPS, received ${parsed.protocol}; context=remote backend candidate`,
    );
  }
  if (parsed.username || parsed.password || parsed.search || parsed.hash) {
    throw new Error(
      "normalizeConnectionOrigin: location=connectionBook; reason=credentials, query, and fragment are not allowed; context=remote backend candidate",
    );
  }
  if (!parsed.hostname.toLowerCase().endsWith(".ts.net")) {
    throw new Error(
      `normalizeConnectionOrigin: location=connectionBook; reason=host ${JSON.stringify(parsed.hostname)} is not an HTTPS *.ts.net host; context=remote backend candidate`,
    );
  }
  const dashboardPath = parsed.pathname.replace(/\/$/, "");
  if (dashboardPath !== "" && dashboardPath !== "/dashboard/ui") {
    throw new Error(
      `normalizeConnectionOrigin: location=connectionBook; reason=path ${JSON.stringify(parsed.pathname)} is not the remote root or /dashboard/ui; context=remote backend candidate`,
    );
  }
  return parsed.origin;
}

function loadPersistedRemoteConnections(): ConnectionBook | null {
  if (typeof window === "undefined") {
    return null;
  }
  const serialized = window.localStorage.getItem(CONNECTION_BOOK_STORAGE_KEY);
  if (serialized === null) {
    return null;
  }
  try {
    const decoded = persistedConnectionBookSchema.safeParse(JSON.parse(serialized));
    if (!decoded.success) {
      return null;
    }
    const remoteEntries = decoded.data.entries;
    const identities = new Set<string>();
    const origins = new Set<string>();
    for (const entry of remoteEntries) {
      if (
        entry.kind !== ClientConnectionKind.Remote ||
        entry.id === "local" ||
        identities.has(entry.id)
      ) {
        return null;
      }
      const normalizedOrigin = normalizeConnectionOrigin(entry.apiBaseUrl);
      if (
        normalizedOrigin !== entry.apiBaseUrl ||
        entry.label !== connectionLabel(normalizedOrigin) ||
        origins.has(normalizedOrigin)
      ) {
        return null;
      }
      identities.add(entry.id);
      origins.add(normalizedOrigin);
    }
    const activeId = remoteEntries.some((entry) => entry.id === decoded.data.activeId)
      ? decoded.data.activeId
      : null;
    return { entries: remoteEntries, activeId };
  } catch {
    return null;
  }
}

export function loadClientConnectionBook(mode: ClientHostKind): ConnectionBook {
  if (mode === "web-browser" || typeof window === "undefined") {
    return localConnectionBook();
  }
  const persisted = loadPersistedRemoteConnections();
  if (mode === "mobile-app") {
    return persisted ?? emptyRemoteConnectionBook();
  }
  const localBook = localConnectionBook();
  if (persisted === null) {
    return localBook;
  }
  return {
    entries: [...localBook.entries, ...persisted.entries],
    activeId: persisted.activeId ?? localBook.activeId,
  };
}

export function persistClientConnectionBook(
  mode: ClientHostKind,
  book: ConnectionBook,
): void {
  if (mode === "web-browser" || typeof window === "undefined") {
    return;
  }
  const remoteEntries = book.entries.filter(
    (entry) => entry.kind === ClientConnectionKind.Remote,
  );
  const activeId = remoteEntries.some((entry) => entry.id === book.activeId)
    ? book.activeId
    : null;
  window.localStorage.setItem(
    CONNECTION_BOOK_STORAGE_KEY,
    JSON.stringify({ entries: remoteEntries, activeId }),
  );
}

export function addRemoteConnection(
  book: ConnectionBook,
  origin: string,
  makeId: IdFactory = () => crypto.randomUUID(),
): ConnectionBook {
  const normalized = normalizeConnectionOrigin(origin);
  const existing = book.entries.find(
    (entry) =>
      entry.kind === ClientConnectionKind.Remote &&
      entry.apiBaseUrl === normalized,
  );
  if (existing !== undefined) {
    return { entries: book.entries, activeId: existing.id };
  }
  const id = makeId();
  const remote: ConnectionEntry = {
    id,
    kind: ClientConnectionKind.Remote,
    label: connectionLabel(normalized),
    apiBaseUrl: normalized,
  };
  return { entries: [...book.entries, remote], activeId: id };
}

export function removeConnection(
  book: ConnectionBook,
  id: string,
): ConnectionBook {
  const selected = book.entries.find((entry) => entry.id === id);
  if (selected === undefined || selected.kind === ClientConnectionKind.Local) {
    return book;
  }
  const entries = book.entries.filter((entry) => entry.id !== id);
  if (book.activeId !== id) {
    return { entries, activeId: book.activeId };
  }
  const fallback = entries.find(
    (entry) => entry.kind === ClientConnectionKind.Local,
  ) ?? entries[0];
  return { entries, activeId: fallback?.id ?? null };
}

export function findActiveConnection(book: ConnectionBook): ConnectionEntry | null {
  if (book.activeId === null) {
    return null;
  }
  return book.entries.find((entry) => entry.id === book.activeId) ?? null;
}

export function hasConfiguredConnection(entry: ConnectionEntry | null): boolean {
  return entry !== null && entry.kind === ClientConnectionKind.Remote;
}

export function setActiveConnection(book: ConnectionBook, id: string): ConnectionBook {
  if (!book.entries.some((entry) => entry.id === id)) {
    return book;
  }
  return { entries: book.entries, activeId: id };
}
