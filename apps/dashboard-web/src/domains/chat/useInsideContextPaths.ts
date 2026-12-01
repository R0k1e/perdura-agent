import { useQuery } from "@tanstack/react-query";
import { dashboardResolveMessageLinks } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { hostPathCandidates, insideContextPaths, type ResolvedHostPath } from "@/primitives/hostPaths";

const NONE: ReadonlyMap<string, ResolvedHostPath> = new Map();

/**
 * Where the absolute paths a text writes fall inside a Context's workspace or
 * the Personal directory, as the Host places them. The Host owns the layout, so
 * the Dashboard asks it through the same read that resolves a message's links
 * instead of recognising an instance directory itself. A text without an
 * absolute path asks nothing.
 */
export function useInsideContextPaths(api: ApiClient | null, connectionId: string, contextId: string, texts: readonly string[]): ReadonlyMap<string, ResolvedHostPath> {
  const candidates = [...new Set(texts.flatMap(hostPathCandidates))].slice(0, 100);
  const resolved = useQuery({
    queryKey: ["host-path-places", connectionId, contextId, candidates],
    enabled: api !== null && candidates.length > 0,
    staleTime: Infinity,
    queryFn: ({ signal }) => dashboardResolveMessageLinks(contextId, { destinations: candidates }, undefined, { signal }, api?.fetch),
    select: insideContextPaths,
  });
  return resolved.data ?? NONE;
}
