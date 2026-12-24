import { useQuery } from "@tanstack/react-query";
import { z } from "zod";
import { useAppServices } from "@/app/providers";
import {
  getPluginAssetUiApiV1PluginsNameVersionAssetGet,
  getPluginConfigUiApiV1PluginsNameVersionConfigGet,
  getPluginDependenciesUiApiV1PluginsNameVersionDependenciesGet,
  getPluginDetailUiApiV1PluginsNameVersionDetailGet,
  getPluginPortsUiApiV1PluginsNamePortsGet,
  pluginCatalogUiApiV1PluginsCatalogGet,
} from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import {
  DashboardBrowserPluginConfigView,
  DashboardIMPluginConfigView,
  DashboardGenericPluginConfigView,
  DashboardMcpPluginConfigView,
  DashboardWebSearchPluginConfigView,
} from "@/generated/ui/schemas";

export const pluginCatalogQueryKey = (connectionId: string) => ["plugins", "catalog", connectionId] as const;

export function usePluginCatalogQuery(connectionId: string, routeApi?: ApiClient) {
  const { api } = useAppServices();
  return useQuery({ queryKey: pluginCatalogQueryKey(connectionId), queryFn: ({ signal }) => pluginCatalogUiApiV1PluginsCatalogGet({ signal }, (routeApi ?? api).fetch) });
}

const pluginDetailQueryKey = (
  connectionId: string,
  name: string,
  version: string,
) => ["plugins", "detail", connectionId, name, version] as const;

export function usePluginDetailQuery(
  connectionId: string,
  name: string,
  version: string,
  routeApi: ApiClient,
) {
  return useQuery({
    queryKey: pluginDetailQueryKey(connectionId, name, version),
    queryFn: ({ signal }) =>
      getPluginDetailUiApiV1PluginsNameVersionDetailGet(
        name,
        version,
        { signal },
        routeApi.fetch,
      ),
  });
}

export const pluginDependencyQueryKey = (
  connectionId: string,
  name: string,
  version: string,
) => ["plugins", "dependencies", connectionId, name, version] as const;

/**
 * Polled while an installation runs. The Host restarts at its end, so reads
 * that fail meanwhile keep the last state and the poll goes on.
 */
export function usePluginDependencyQuery(
  connectionId: string,
  name: string,
  version: string,
  routeApi: ApiClient,
) {
  return useQuery({
    queryKey: pluginDependencyQueryKey(connectionId, name, version),
    queryFn: ({ signal }) =>
      getPluginDependenciesUiApiV1PluginsNameVersionDependenciesGet(
        name,
        version,
        { signal },
        routeApi.fetch,
      ),
    refetchInterval: (query) => {
      const state = query.state.data?.state;
      return state === "installing" || state === "restarting" ? 1000 : false;
    },
  });
}

const pluginPortsQueryKey = (connectionId: string, name: string) =>
  ["plugins", "ports", connectionId, name] as const;

/**
 * The ports one package declares. Keyed by plugin name rather than by exact
 * version, because the endpoint is: a port is a name the package's own dashboard
 * addresses. `enabled` keeps a package that declares no port surface from asking.
 */
export function usePluginPortsQuery(
  connectionId: string,
  name: string,
  enabled: boolean,
  routeApi: ApiClient,
) {
  return useQuery({
    enabled,
    queryKey: pluginPortsQueryKey(connectionId, name),
    queryFn: ({ signal }) =>
      getPluginPortsUiApiV1PluginsNamePortsGet(name, { signal }, routeApi.fetch),
  });
}

const pluginAssetQueryKey = (
  connectionId: string,
  name: string,
  version: string,
  path: string,
) => ["plugins", "asset", connectionId, name, version, path] as const;

// Lazily fetched: a Skill folder can hold many files, so a listing entry only
// reads its content once the caller opens it (`enabled`), matching the Files
// center view's own on-demand file read.
export function usePluginAssetQuery(
  connectionId: string,
  name: string,
  version: string,
  path: string,
  enabled: boolean,
  routeApi: ApiClient,
) {
  return useQuery({
    enabled,
    queryKey: pluginAssetQueryKey(connectionId, name, version, path),
    queryFn: async ({ signal }) => {
      const blob = await getPluginAssetUiApiV1PluginsNameVersionAssetGet(
        name,
        version,
        { path },
        { signal },
        routeApi.fetch,
      );
      return blob.text();
    },
  });
}

export const pluginConfigurationQueryKey = (
  connectionId: string,
  name: string,
  version: string,
) => [
  "plugins",
  "configuration",
  connectionId,
  name,
  version,
] as const;

export function usePluginConfigurationQuery(
  connectionId: string,
  name: string,
  version: string,
  routeApi: ApiClient,
) {
  return useQuery({
    enabled: name !== "",
    queryKey: pluginConfigurationQueryKey(
      connectionId,
      name,
      version,
        ),
    queryFn: ({ signal }) =>
      readPluginConfiguration(name, version, routeApi, signal),
  });
}

/**
 * Every scope answers with the same view, so every scope is validated the same
 * way. A response admitted on weaker terms at one scope than another is exactly
 * the second shape this surface no longer has.
 */
async function readPluginConfiguration(
  name: string,
  version: string,
  routeApi: ApiClient,
  signal: AbortSignal,
): Promise<PluginConfigViewOutput> {
  return parsePluginConfigView(
    await requestPluginConfiguration(name, version, routeApi, signal),
  );
}

async function requestPluginConfiguration(name: string, version: string, routeApi: ApiClient, signal: AbortSignal): Promise<unknown> {
  return getPluginConfigUiApiV1PluginsNameVersionConfigGet(name, version, { signal }, routeApi.fetch);
}

const PluginConfigViewSchema = z.discriminatedUnion("editor_kind", [
  DashboardGenericPluginConfigView,
  DashboardBrowserPluginConfigView,
  DashboardIMPluginConfigView,
  DashboardMcpPluginConfigView,
  DashboardWebSearchPluginConfigView,
]);

export type PluginConfigViewOutput = z.output<typeof PluginConfigViewSchema>;

export function parsePluginConfigView(view: unknown): PluginConfigViewOutput {
  return PluginConfigViewSchema.parse(view);
}
