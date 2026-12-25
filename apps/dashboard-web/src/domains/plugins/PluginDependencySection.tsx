import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  cancelPluginDependenciesUiApiV1PluginsNameVersionDependenciesCancelPost,
  installPluginDependenciesUiApiV1PluginsNameVersionDependenciesInstallPost,
} from "@/generated/ui/client";
import type { DashboardPluginDependencyViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n";
import type { ApiClient } from "@/infra/platform/apiClient";
import { FailureDetails, FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { Cluster, Text } from "@/primitives/StyleUtilities";
import { PluginDetailSection } from "./PluginDetailSection";
import { pluginDependencyQueryKey, usePluginDependencyQuery } from "./pluginRouteQueries";

/**
 * What one plugin still needs on the Host, the action that installs it and the
 * one that stops a running installation.
 * A plugin that needs nothing shows nothing, except right after the install
 * this reader watched.
 */
export function PluginDependencySection({ connectionId, name, routeApi, version }: {
  connectionId: string;
  name: string;
  routeApi: ApiClient;
  version: string;
}) {
  const queryClient = useQueryClient();
  const [watched, setWatched] = useState(false);
  const dependency = usePluginDependencyQuery(connectionId, name, version, routeApi);
  const show = (stated: DashboardPluginDependencyViewOutput) => queryClient.setQueryData(
    pluginDependencyQueryKey(connectionId, name, version),
    stated,
  );
  const install = useMutation({
    mutationFn: () => installPluginDependenciesUiApiV1PluginsNameVersionDependenciesInstallPost(
      name,
      version,
      mutationRequestOptions(createMutationIntent({ name, version })),
      routeApi.fetch,
    ),
    onSuccess: show,
  });
  const cancel = useMutation({
    mutationFn: () => cancelPluginDependenciesUiApiV1PluginsNameVersionDependenciesCancelPost(
      name,
      version,
      mutationRequestOptions(createMutationIntent({ name, version })),
      routeApi.fetch,
    ),
    onSuccess: show,
  });
  const state = dependency.data?.state;
  const underway = state === "installing" || state === "restarting";
  const finished = watched && state === "ready";

  useEffect(() => {
    if (underway) setWatched(true);
  }, [underway]);
  useEffect(() => {
    if (finished) void queryClient.invalidateQueries({ queryKey: ["plugins"] });
  }, [finished, queryClient]);

  if (dependency.data === undefined || (state === "ready" && !finished)) return null;
  const requirements = dependency.data.requirements.join(", ");
  return (
    <PluginDetailSection headingId="plugin-dependencies-heading" title={t("plugins.dependencies.title")}>
      {underway ? <LoadingIndicator label={progressLabel(dependency.data)} showLabel /> : null}
      {finished ? <Text as="p" role="prose">{t("plugins.dependencies.installed", { requirements })}</Text> : null}
      {state === "missing" ? <Text as="p" role="prose">{t("plugins.dependencies.missing", { requirements })}</Text> : null}
      {state === "failed" ? (
        <FailureNote context={t("plugins.dependencies.failed", { requirements })} failure={failureHeadline(dependency.data.failure ?? "")}>
          <FailureDetails evidence={dependency.data.failure ?? ""} />
        </FailureNote>
      ) : null}
      {state === "missing" || state === "failed" ? <>
        <Text as="p" role="prose" tone="secondary">{t("plugins.dependencies.restarts")}</Text>
        <Cluster>
          <Button disabled={install.isPending} onClick={() => install.mutate()} size="sm" variant="primary">
            {t(state === "failed" ? "plugins.dependencies.retry" : "plugins.dependencies.install")}
          </Button>
        </Cluster>
      </> : null}
      {state === "installing" ? (
        <Cluster>
          <Button disabled={cancel.isPending} onClick={() => cancel.mutate()} size="sm" variant="secondary">
            {t("plugins.dependencies.cancel")}
          </Button>
        </Cluster>
      ) : null}
      <FailureNote failure={install.error ?? cancel.error} />
    </PluginDetailSection>
  );
}

function progressLabel(dependency: DashboardPluginDependencyViewOutput): string {
  if (dependency.state === "restarting") return t("plugins.dependencies.restarting");
  return t(dependency.stage === "provisioning"
    ? "plugins.dependencies.provisioning"
    : "plugins.dependencies.installing");
}

/** The first line names what failed; the rest is the installer's own output. */
function failureHeadline(failure: string): string {
  return failure.split("\n", 1)[0] ?? failure;
}
