import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useClientConnectionState } from "./clientConnectionState";
import { useAppServices } from "./providers";
import { DashboardProjectionEvent } from "@/generated/ui/schemas";
import { getDashboardProjectionsEventsUrl } from "@/generated/ui/client";
import { openManagedEventSource } from "@/infra/eventSourceLifecycle";
import { queryBelongsToConnection, queryConcernsContexts } from "@/infra/query/keys";
import { readIsChangedBy, readsOfFamilies } from "@/infra/query/eventFamilies";
import type { ConnectionEntry } from "@/infra/platform/connectionBook";

/** One connection stream invalidates served queries; it owns no domain copy. */
const ProjectionConnections = createContext<ReadonlySet<string>>(new Set());

/** Changes arriving inside this window merge into one refetch per affected read. */
export const PROJECTION_COALESCE_MS = 100;

export function useConnectionProjectionStatus(connectionId: string): boolean {
  return useContext(ProjectionConnections).has(connectionId);
}

export function NativeProjectionReconciler({ children, enabled = true }: { children?: ReactNode; enabled?: boolean }) {
  const { connectionBook } = useClientConnectionState();
  const [connected, setConnected] = useState<ReadonlySet<string>>(new Set());
  const report = useCallback((connectionId: string, value: boolean) => setConnected((current) => {
    if (current.has(connectionId) === value) return current;
    const next = new Set(current);
    if (value) next.add(connectionId); else next.delete(connectionId);
    return next;
  }), []);
  return <ProjectionConnections.Provider value={connected}>{enabled ? connectionBook.entries.map((connection) => <ConnectionProjection key={connection.id} connection={connection} report={report} />) : null}{children}</ProjectionConnections.Provider>;
}

/** What one event can change: the Context it names (null for every Context) and the kinds of read, null for all. */
type ContextScope = { reads: Set<string> | null };

function ConnectionProjection({ connection, report }: { connection: ConnectionEntry; report: (connectionId: string, connected: boolean) => void }) {
  const { clientFor } = useAppServices();
  const api = clientFor(connection.apiBaseUrl);
  const client = useQueryClient();
  useEffect(() => {
    // One refresh round is in flight at a time; hints that arrive during it
    // coalesce into one following round, and a full refresh outranks a change.
    let running = false;
    // The stream restarts whenever another subscription joins or leaves the shared
    // transport and announces a full refresh each time. Only a stream that has
    // failed since its last refresh may have missed other Instance reads. Host
    // administration is announced against each stream's own starting point, so a
    // change between one stream's end and the next one's start is announced by
    // neither: a healthy restart rereads it with the Context reads.
    let lapsed = true;
    let full = false;
    let backend = false;
    // Changes since the last round by the Context they name, with the kinds of read each can change.
    // A change that names no Context concerns every Context-owned read, and an event whose families the
    // table does not classify concerns every read of its Context: correctness before narrowness.
    const contexts = new Map<string, ContextScope>();
    let everyContext: ContextScope | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const merge = (scope: ContextScope | null, reads: ReadonlySet<string> | null): ContextScope => {
      if (scope === null) return { reads: reads === null ? null : new Set(reads) };
      if (scope.reads === null) return scope;
      if (reads === null) return { reads: null };
      for (const read of reads) scope.reads.add(read);
      return scope;
    };
    const pending = (): boolean => full || backend || everyContext !== null || contexts.size > 0;
    const flush = (): void => {
      if (timer !== null) { clearTimeout(timer); timer = null; }
      if (running || !pending()) return;
      running = true;
      const wholeConnection = full;
      const withBackend = backend;
      const everything = everyContext;
      const named = new Map(contexts);
      full = false; backend = false; everyContext = null; contexts.clear();
      const belongs = wholeConnection
        ? (key: readonly unknown[]) => queryBelongsToConnection(key, connection.id, api.rootUrl())
        : (key: readonly unknown[]) => {
          if (withBackend && key[0] === "backend" && queryBelongsToConnection(key, connection.id, api.rootUrl())) return true;
          if (everything !== null && readIsChangedBy(key, connection.id, everything.reads)) return true;
          for (const [contextId, scope] of named) {
            if (queryConcernsContexts(key, connection.id, new Set([contextId])) && readIsChangedBy(key, connection.id, scope.reads)) return true;
          }
          return false;
        };
      void client.invalidateQueries({ predicate: (query) => belongs(query.queryKey) }).finally(() => {
        running = false;
        flush();
      });
    };
    const schedule = (immediately: boolean): void => {
      if (immediately) { flush(); return; }
      if (timer === null) timer = setTimeout(flush, PROJECTION_COALESCE_MS);
    };
    const stream = openManagedEventSource({
      api,
      url: api.url(getDashboardProjectionsEventsUrl()),
      eventNames: ["full_refresh", "changed", "keepalive"],
      reconnectOnError: true,
      onOpen: () => report(connection.id, true),
      onError: () => { lapsed = true; report(connection.id, false); },
      onMessage: (event) => {
        let payload: unknown;
        try { payload = JSON.parse(event.data); } catch { return false; }
        const projection = DashboardProjectionEvent.safeParse(payload);
        // A change the contract no longer parses is still a change: it refreshes every Context read.
        const raw = payload as { kind?: unknown; context_id?: unknown; families?: unknown };
        const families: readonly string[] = projection.success ? projection.data.families : Array.isArray(raw.families) ? raw.families.map(String) : [];
        const kind = projection.success ? projection.data.kind : raw.kind;
        const contextId = projection.success ? projection.data.context_id : typeof raw.context_id === "string" ? raw.context_id : null;
        if (kind === "full_refresh") {
          if (lapsed) full = true; else { everyContext = merge(everyContext, null); backend = true; }
          lapsed = false;
          schedule(full);
        } else if (kind === "changed") {
          if (families.includes("backend")) backend = true;
          const contextFamilies = families.filter((family) => family !== "backend");
          if (contextFamilies.length > 0 || !projection.success) {
            const reads = contextId == null ? null : readsOfFamilies(contextFamilies);
            if (contextId != null && reads === null) console.debug("projection event without a classified family refetches every read of its Context", { contextId, families });
            if (contextId == null) everyContext = merge(everyContext, null);
            else contexts.set(contextId, merge(contexts.get(contextId) ?? null, reads));
          }
          schedule(false);
        }
        return false;
      },
    });
    return () => { stream.close(); if (timer !== null) clearTimeout(timer); report(connection.id, false); };
  }, [api, client, connection.id, report]);
  return null;
}
