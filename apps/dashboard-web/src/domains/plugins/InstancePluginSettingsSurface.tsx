import { Grid, Text } from "@/primitives/StyleUtilities";
import { useEffect, useMemo, useState } from "react";
import { Funnel, MagnifyingGlass, PuzzlePiece } from "@phosphor-icons/react";
import { useQueryClient } from "@tanstack/react-query";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { useAppServices } from "@/app/providers";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import {
  activatePluginUiApiV1PluginsNameVersionActivatePost,
  deactivatePluginUiApiV1PluginsNameDeactivatePost,
  removePluginFamilyUiApiV1PluginsNameDelete,
  removePluginUiApiV1PluginsNameVersionDelete,
} from "@/generated/ui/client";
import type { PluginBindingsViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { useAction } from "@/primitives/useAction";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { PluginSettingsBrowser } from "./PluginSettingsBrowser";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { PluginCatalogList } from "./PluginCatalogList";
import { PluginCatalogToolbar } from "./PluginCatalogToolbar";
import { PluginDetailBack, PluginDetailPane } from "./PluginDetailPane";
import { PluginExternalImportPanel } from "./PluginExternalImportPanel";
import {
  buildPluginCatalogFilterOptions,
  DEFAULT_PLUGIN_CATALOG_FILTERS,
  pluginMatchesCatalogFilters,
  type PluginCatalogFilters,
} from "./PluginsRouteFilterOptions";
import {
  describePluginFamilyRemovalRefusal,
  describePluginRemovalRefusal,
  reconcilePluginSelection,
} from "./pluginDetailModel";
import {
  pluginCatalogQueryKey,
  usePluginCatalogQuery,
} from "./pluginRouteQueries";
import { hint } from "@/primitives/tooltip";

export function InstancePluginSettingsSurface() {
  const { api } = useAppServices();
  const { activeConnection } = useClientConnectionState();
  const queryClient = useQueryClient();
  const selectedPluginTarget = useWorkspaceStore((state) => state.selectedPluginTarget);
  const { commitWorkspaceSnapshot, snapshotFromWorkspace } = useWorkspaceNavigation();
  const routeApi = api;
  const connectionId = activeConnection?.id ?? "inactive";
  const query = usePluginCatalogQuery(connectionId);
  const [filters, setFilters] = useState<PluginCatalogFilters>(
    DEFAULT_PLUGIN_CATALOG_FILTERS,
  );
  const [searchQuery, setSearchQuery] = useState("");
  const compactDetailOpen = selectedPluginTarget !== null;
  const [importDialogOpen, setImportDialogOpen] = useState(false);
  const { busy, failure: actionError, run, setFailure: setActionError } = useAction();
  const [actionKey, setActionKey] = useState<string | null>(null);
  const busyKey = busy ? actionKey : null;
  const catalog = query.data;
  const packages = catalog?.packages ?? [];
  const bindings = catalog?.bindings ?? EMPTY_BINDINGS;
  const options = useMemo(
    () => buildPluginCatalogFilterOptions(packages, bindings),
    [bindings, packages],
  );
  const visiblePackages = useMemo(
    () => packages.filter((family) =>
      pluginMatchesCatalogFilters(
        family,
        bindings,
        filters,
        searchQuery,
      ),
    ),
    [bindings, filters, packages, searchQuery],
  );
  const selectedName = reconcilePluginSelection(visiblePackages, selectedPluginTarget);
  const selectedFamily = selectedName === null
    ? null
    : visiblePackages.find((family) => family.name === selectedName) ?? null;

  useEffect(() => {
    if (catalog === undefined || query.error !== null || selectedPluginTarget === null || selectedPluginTarget === selectedName) {
      return;
    }
    commitWorkspaceSnapshot(
      { ...snapshotFromWorkspace(), pluginTarget: selectedName },
      "replace",
    );
  }, [catalog, query.error, selectedName, selectedPluginTarget, commitWorkspaceSnapshot, snapshotFromWorkspace]);

  async function refreshCatalog(): Promise<void> {
    await queryClient.invalidateQueries({
      queryKey: pluginCatalogQueryKey(connectionId),
    });
  }

  async function runAction(key: string, action: () => Promise<unknown>) {
    setActionKey(key);
    await run(async () => {
      await action();
      await refreshCatalog();
    });
  }

  function selectFamily(name: string): void {
    commitWorkspaceSnapshot({ ...snapshotFromWorkspace(), pluginTarget: name }, "push");
  }

  function returnToCatalog(): void {
    commitWorkspaceSnapshot({ ...snapshotFromWorkspace(), pluginTarget: null }, "push");
    if (selectedName === null) {
      return;
    }
    queueMicrotask(() => {
      const selectedRow = [...document.querySelectorAll<HTMLButtonElement>(
        ".plugin-catalog-row[data-plugin-name]",
      )].find((row) => row.dataset.pluginName === selectedName);
      selectedRow?.focus();
    });
  }

  const catalogReadState = <>
            {query.isLoading ? <LoadingIndicator label={t("plugins.catalog.loading")} /> : null}
            {query.error !== null ? (
              <Grid columns="implicit" gap="normal" className="plugin-detail-inline-state">
                <FailureNote failure={query.error} />
                <Button onClick={() => void query.refetch()} size="sm">{t("plugins.catalog.retry")}</Button>
              </Grid>
            ) : null}
  </>;

  const content = (
    <PluginSettingsBrowser scope="instance" detailOpen={compactDetailOpen} actions={
      <Button
        className="plugin-package-import"
        onClick={() => setImportDialogOpen(true)}
        size="sm"
        {...hint(t("plugins.catalog.importHint"))}
        variant="primary"
      >
        <MagnifyingGlass aria-hidden="true" size={14} />
        {t("plugins.catalog.import")}
      </Button>
    } toolbar={<>
      <Grid columns="single" gap="normal" className="plugin-catalog-head">
        <PluginCatalogToolbar
          filters={filters}
          onFiltersChange={setFilters}
          onSearchQueryChange={setSearchQuery}
          options={options}
          searchQuery={searchQuery}
        />
        {compactDetailOpen ? null : <FailureNote className="plugin-catalog-error" failure={actionError} />}
      </Grid>
      </>} list={<>
            {compactDetailOpen ? null : catalogReadState}
            {!query.isLoading && query.error === null && visiblePackages.length === 0 ? (
              <SurfaceEmptyState
                body={packages.length === 0 ? t("plugins.catalog.noneInstalledHelp") : undefined}
                action={packages.length === 0 ? <Button size="sm" onClick={() => setImportDialogOpen(true)}>{t("plugins.catalog.import")}</Button> :
                  <Button
                    onClick={() => {
                      setFilters(DEFAULT_PLUGIN_CATALOG_FILTERS);
                      setSearchQuery("");
                    }}
                    size="sm"
                  >
                    {t("plugins.catalog.clearFilters")}
                  </Button>
                }
                icon={packages.length === 0 ? <PuzzlePiece aria-hidden="true" size={20} /> : <Funnel aria-hidden="true" size={20} />}
                title={t(packages.length === 0 ? "plugins.catalog.noneInstalled" : "plugins.catalog.empty")}
              />
            ) : null}
            <PluginCatalogList
              bindings={bindings}
              families={visiblePackages}
              onSelect={selectFamily}
              selectedName={selectedName}
            />
            {query.isLoading || query.error !== null ? null : (
              <Text as="p" role="supporting" className="plugin-catalog-note">{t("plugins.settings.instanceNote")}</Text>
            )}
      </>} detail={<>
          {compactDetailOpen ? catalogReadState : null}
          {compactDetailOpen && (query.isLoading || query.error !== null) ? <PluginDetailBack onBack={returnToCatalog} /> : null}
          {compactDetailOpen ? <FailureNote className="plugin-catalog-error" failure={actionError} /> : null}
          {query.isLoading || query.error !== null ? null : selectedFamily === null ? (!query.isLoading && query.error === null && packages.length > 0 ? (
            <SurfaceEmptyState
              icon={<PuzzlePiece aria-hidden="true" size={20} />}
              title={t("plugins.detail.filteredEmpty")}
            />
          ) : null) : (
            <PluginDetailPane
              bindings={bindings}
              busyKey={busyKey}
              connectionId={connectionId}
              family={selectedFamily}
              onActivate={(version) => runAction(
                `activate:${selectedFamily.name}:${version}`,
                () => activatePluginUiApiV1PluginsNameVersionActivatePost(
                  selectedFamily.name,
                  version,
                  mutationRequestOptions(createMutationIntent({
                    name: selectedFamily.name,
                    version,
                    scope: "instance",
                  })),
                  routeApi.fetch,
                ),
              )}
              onBack={returnToCatalog}
              onDeactivate={() => runAction(
                `deactivate:${selectedFamily.name}`,
                () => deactivatePluginUiApiV1PluginsNameDeactivatePost(
                  selectedFamily.name,
                  mutationRequestOptions(createMutationIntent({
                    name: selectedFamily.name,
                    scope: "instance",
                  })),
                  routeApi.fetch,
                ),
              )}
              onDeleteVersion={(version) => runAction(
                `delete-version:${selectedFamily.name}:${version}`,
                async () => {
                  const result = await removePluginUiApiV1PluginsNameVersionDelete(
                    selectedFamily.name,
                    version,
                    mutationRequestOptions(createMutationIntent({
                      name: selectedFamily.name,
                      version,
                    })),
                    routeApi.fetch,
                  );
                  if (result.refusal !== null) {
                    setActionError(describePluginRemovalRefusal(result.refusal));
                  }
                },
              )}
              onDeletePackage={() => runAction(
                `delete-package:${selectedFamily.name}`,
                async () => {
                  const result = await removePluginFamilyUiApiV1PluginsNameDelete(
                    selectedFamily.name,
                    mutationRequestOptions(createMutationIntent({
                      name: selectedFamily.name,
                    })),
                    routeApi.fetch,
                  );
                  if (result.refusal !== null) {
                    setActionError(describePluginFamilyRemovalRefusal(result.refusal));
                  }
                },
              )}
              routeApi={routeApi}
            />
          )}
      </>} />
  );

  return (
    <>
      {content}
      <PluginExternalImportPanel
        onCatalogChanged={refreshCatalog}
        onClose={() => setImportDialogOpen(false)}
        onError={setActionError}
        open={importDialogOpen}
        routeApi={routeApi}
      />
    </>
  );
}

const EMPTY_BINDINGS: PluginBindingsViewOutput = { instance: [] };
