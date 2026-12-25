import { Grid } from "@/primitives/StyleUtilities";
import { PermissionsSettings } from "./PermissionsSettings";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { ArrowLeft, MagnifyingGlass } from "@phosphor-icons/react";
import { useQueryClient } from "@tanstack/react-query";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { useAppServices } from "@/app/providers";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useWorkspaceStore } from "@/app/workspaceStore";
import {
  patchInstanceScopedSettingsEndpointUiApiV1SettingsInstancePatch,
  patchContextScopedSettingsEndpointUiApiV1ContextsContextIdSettingsPatch,
} from "@/generated/ui/client";
import type { ScopedSettingsPatch, DashboardScopedSettingsDocumentView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { getLocale } from "@/infra/i18n/locale";
import {
  createMutationIntent,
  mutationRequestOptions,
} from "@/infra/platform/mutationIntent";
import {
  scopedSettingsDocumentQueryKey,
  useScopedSettingsDocumentQuery,
} from "@/infra/query/scopedSettingsDocumentQuery";
import { useBackendSectionQuery } from "@/infra/query/backendSectionQuery";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SearchField } from "@/primitives/SearchField";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { SettingsSectionFrame } from "@/primitives/settingsDisplay";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { nextTabIndex } from "@/primitives/tabs/keyboard";
import { ProductPage } from "@/shell/ProductPage";
import type { ApiClient } from "@/infra/platform/apiClient";
import { ConnectionsGroup } from "./BackendSection";
import { GeneralSettingsSection } from "./GeneralSettingsSection";
import { SystemPathsInHealthCards } from "./SystemSection";
import {
  localizeSettingsDocument,
  type LocalizedSettingsDocument,
  type LocalizedSettingsSurface,
} from "./settingsPresentation";
import { ModelsSection } from "./ModelsSection";
import { SecretsSection } from "./SecretsSection";
import { ScopedSettingsSection } from "./ScopedSettingsSection";
import { createScopedSettingsSaveQueueOwner } from "./scopedSettingsSaveQueue";
import { SettingsDraftRecoveryContext } from "./SettingsDraftRecovery";
import { ApiError } from "@/infra/platform/apiError";
import type { ScopedSettingsTarget } from "./scopedSettingsTarget";

import {
  scopedSettingsDocumentMatchesTarget,
} from "./scopedSettingsState";
import {
  buildSettingsSearchTargets,
  filterSettingsSearchTargets,
  settingsGroupAnchorId,
  type SettingsSearchTarget,
} from "./settingsSearch";
import {
  buildSettingsNavItems,
  resolveSettingsSurface,
  type SettingsNavItem,
} from "./settingsSurfaceRegistry";

const ObservabilityRouteView = lazy(() => import("@/domains/observability/ObservabilityRouteView").then((module) => ({ default: module.ObservabilityRouteView })));
const InstancePluginSettingsSurface = lazy(() => import("@/domains/plugins/InstancePluginSettingsSurface").then((module) => ({ default: module.InstancePluginSettingsSurface })));
const ContextPluginSettingsRoute = lazy(() => import("@/domains/plugins/ContextPluginSettingsRoute").then((module) => ({ default: module.ContextPluginSettingsRoute })));
const INSTANCE_SETTINGS_TARGET: ScopedSettingsTarget = { scope: "instance" };

export function BackendSettingsRouteView() {
  const { api } = useAppServices();
  const { activeConnection } = useClientConnectionState();
  return <ProductPage><SettingsDocumentSurface api={api} connectionId={activeConnection?.id ?? "inactive"} target={INSTANCE_SETTINGS_TARGET} /></ProductPage>;
}

export function SettingsDocumentSurface({ api, connectionId, target: scopedSettingsTarget, contextConfiguration }: { api: ApiClient; connectionId: string; target: ScopedSettingsTarget; contextConfiguration?: ReactNode }) {
  const selectedSettingsSection = useWorkspaceStore((state) => state.selectedSettingsSection);
  const { commitWorkspaceSnapshot, snapshotFromWorkspace } = useWorkspaceNavigation();
  const setSelectedSettingsSection = useCallback((section: string | null) => commitWorkspaceSnapshot({ ...snapshotFromWorkspace(), settingsSection: section }, "push"), [commitWorkspaceSnapshot, snapshotFromWorkspace]);
  const queryClient = useQueryClient();
  const [pendingAnchor, setPendingAnchor] = useState<Readonly<{ id: string; fallbackId: string | null }> | null>(null);
  const ownerView = scopedSettingsTarget.scope === "context";
  const diagnostics = !ownerView && selectedSettingsSection === "diagnostics";
  const plugins = selectedSettingsSection === "plugins";
  const specialSection = diagnostics || plugins;
  const diagnosticsLabel = t("personal.runtimeDiagnostics");
  const scopeCacheId = connectionId;
  const scopedSettingsQueryKey = scopedSettingsDocumentQueryKey(scopeCacheId, scopedSettingsTarget);
  const backendSectionQuery = useBackendSectionQuery({ enabled: !ownerView });
  const scopedSettingsQuery = useScopedSettingsDocumentQuery(scopeCacheId, scopedSettingsTarget, { api });
  const readOnly = scopedSettingsQuery.data?.read_only === true || (scopedSettingsTarget.scope === "context" && scopedSettingsTarget.inferenceId !== null);
  const scopeIdentity = JSON.stringify(scopedSettingsQueryKey);
  const saveQueue = useMemo(() => createScopedSettingsSaveQueueOwner(queryClient, scopeIdentity, async (patch, revision) => {
    const intent = createMutationIntent({ patch, revision });
    try {
      const request = () => {
        if (scopedSettingsTarget.scope === "instance") return patchInstanceScopedSettingsEndpointUiApiV1SettingsInstancePatch(intent.patch, mutationRequestOptions(intent), api.fetch);
        if (scopedSettingsTarget.inferenceId !== null || revision === null) throw new Error("A settings write requires a live Context and its observed revision");
        return patchContextScopedSettingsEndpointUiApiV1ContextsContextIdSettingsPatch(scopedSettingsTarget.contextId, { expected_revision: revision, patch: intent.patch }, mutationRequestOptions(intent), api.fetch);
      };
      const document = await request();
      await queryClient.cancelQueries({ queryKey: scopedSettingsQueryKey });
      queryClient.setQueryData<DashboardScopedSettingsDocumentView>(scopedSettingsQueryKey, (current) =>
        current?.revision !== null && current?.revision !== undefined && document.revision !== null && document.revision !== undefined && current.revision > document.revision ? current : document,
      );
      return document.revision ?? null;
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) await queryClient.invalidateQueries({ queryKey: scopedSettingsQueryKey });
      throw failure;
    }
  }), [api, queryClient, scopeIdentity]);
  useEffect(() => {
    saveQueue.retain();
    return () => saveQueue.release();
  }, [saveQueue]);
  const observedRevision = scopedSettingsQuery.data?.revision ?? null;
  const saveScopedSettings = useCallback((patch: ScopedSettingsPatch) => saveQueue.save(patch, observedRevision), [saveQueue, observedRevision]);
  const draftRecovery = {
    retry: async (patch: ScopedSettingsPatch) => {
      const observed = queryClient.getQueryData<DashboardScopedSettingsDocumentView>(scopedSettingsQueryKey);
      saveQueue.resetFailure();
      await saveQueue.save(patch, observed?.revision ?? null);
    },
    reload: async () => {
      const refreshed = await scopedSettingsQuery.refetch({ throwOnError: true });
      if (refreshed.data === undefined) throw new Error("Settings reload returned no document");
      saveQueue.resetFailure();
      return refreshed.data;
    },
  };
  const rawScopedSettingsDocument =
    scopedSettingsQuery.data !== undefined &&
    scopedSettingsDocumentMatchesTarget(
      scopedSettingsQuery.data,
      scopedSettingsTarget,
    )
      ? scopedSettingsQuery.data
      : null;
  const activeLocale = getLocale();
  const scopedSettingsDocument = useMemo(
    () =>
      rawScopedSettingsDocument === null
        ? null
        : localizeSettingsDocument(rawScopedSettingsDocument),
    [activeLocale, rawScopedSettingsDocument],
  );
  const scopedSettingsFailed =
    scopedSettingsDocument === null && scopedSettingsQuery.error instanceof Error;
  const scopedSettingsLoading =
    (scopedSettingsQuery.isLoading || scopedSettingsQuery.isFetching) &&
    scopedSettingsDocument === null;
  const surfaces = scopedSettingsDocument?.surfaces ?? [];
  // Diagnostics stays last and stays reachable when the settings read is what failed.
  const navItems = useMemo(() => {
    const items = buildSettingsNavItems(surfaces.filter((surface) => surface.id !== "diagnostics"));
    items.push({ id: "plugins", label: t("personal.plugins") });
    if (!ownerView) items.push({ id: "diagnostics", label: diagnosticsLabel });
    return items;
  }, [surfaces, ownerView, diagnosticsLabel]);
  const searchTargets = useMemo(() => {
    const targets: SettingsSearchTarget[] = scopedSettingsDocument === null ? [] : buildSettingsSearchTargets(scopedSettingsDocument);
    const pluginsLabel = t("personal.plugins");
    targets.push({ id: "surface:plugins", kind: "surface", surfaceId: "plugins", groupId: null, anchorId: null, label: pluginsLabel, path: [pluginsLabel], searchText: pluginsLabel.toLocaleLowerCase() });
    if (!ownerView && !targets.some((target) => target.id === "surface:diagnostics")) targets.push({
      id: "surface:diagnostics",
      kind: "surface",
      surfaceId: "diagnostics",
      groupId: null,
      anchorId: null,
      label: diagnosticsLabel,
      path: [diagnosticsLabel],
      searchText: diagnosticsLabel.toLocaleLowerCase(),
    });
    return targets;
  }, [scopedSettingsDocument, ownerView, diagnosticsLabel]);
  const activeSurface = resolveSettingsSurface(
    specialSection ? null : selectedSettingsSection,
    surfaces,
  );
  useEffect(() => {
    if (!specialSection && selectedSettingsSection !== null && activeSurface !== null && selectedSettingsSection !== activeSurface.id) {
      commitWorkspaceSnapshot({ ...snapshotFromWorkspace(), settingsSection: activeSurface.id }, "replace");
    }
  }, [activeSurface, specialSection, selectedSettingsSection, commitWorkspaceSnapshot, snapshotFromWorkspace]);
  const activeSectionId = specialSection ? selectedSettingsSection : activeSurface?.id ?? null;
  const activeNavItem = navItems.find((item) => item.id === activeSectionId) ?? null;

  useEffect(() => {
    if (pendingAnchor === null || activeSurface === null) {
      return;
    }
    // A field hidden behind its prerequisite lands on its group instead.
    const anchor = document.getElementById(pendingAnchor.id)
      ?? (pendingAnchor.fallbackId === null ? null : document.getElementById(pendingAnchor.fallbackId));
    if (anchor === null) {
      return;
    }
    for (let ancestor = anchor.parentElement; ancestor !== null; ancestor = ancestor.parentElement) {
      if (ancestor instanceof HTMLDetailsElement) ancestor.open = true;
    }
    anchor.scrollIntoView({ block: "center" });
    anchor.focus({ preventScroll: true });
    setPendingAnchor(null);
  }, [activeSurface, pendingAnchor]);

  function selectSearchTarget(searchTarget: SettingsSearchTarget) {
    setPendingAnchor({
      id: searchTarget.anchorId ?? "settings-tabpanel",
      fallbackId: searchTarget.groupId === null ? null : settingsGroupAnchorId(searchTarget.groupId),
    });
    setSelectedSettingsSection(searchTarget.surfaceId);
  }

  const diagnosticsSurface = surfaces.find((surface) => surface.id === "diagnostics") ?? null;
  const pluginOrPermissionPanel = <Suspense fallback={<LoadingIndicator layout="block" />}>
    {plugins ? scopedSettingsTarget.scope === "context" ? <ContextPluginSettingsRoute target={{ connectionId, contextId: scopedSettingsTarget.contextId, inferenceId: scopedSettingsTarget.inferenceId }} /> : <InstancePluginSettingsSurface /> : null}
  </Suspense>;

  const content = (
    <Grid columns="single" className="settings-shell" data-diagnostics={diagnostics}>
      <SplitSurface className="settings-layout" data-phone-view={selectedSettingsSection === null ? "list" : "detail"}>
        <SettingsNavRail
          activeSurfaceId={activeSectionId}
          items={navItems}
          onSelectSurface={setSelectedSettingsSection}
          onSelectTarget={selectSearchTarget}
          searchTargets={searchTargets}
        />
        <SplitSurfacePane
          as="section"
          className="settings-panel"
          flow="grid"
          gap="loose"
          key={scopeIdentity}
          kind="detail"
        >
          {activeNavItem === null ? null : <header className="settings-page-heading"><Button className="settings-back" variant="ghost" size="sm" onClick={() => setSelectedSettingsSection(null)}><ArrowLeft aria-hidden="true" size={16} />{t("settings.routeView.backToSections")}</Button><h1>{activeNavItem.label}</h1></header>}
          {specialSection ? <section aria-labelledby={`settings-tab-${activeSectionId}`} id="settings-tabpanel" role="tabpanel" tabIndex={-1}>{diagnostics ? <DiagnosticsSurface document={scopedSettingsDocument} groups={diagnosticsSurface?.groups ?? []} onSave={saveScopedSettings} readOnly={readOnly} target={scopedSettingsTarget} /> : pluginOrPermissionPanel}</section> : <>
          {scopedSettingsLoading ? (
            <LoadingIndicator label={t("settings.routeView.loadingSettings")} />
          ) : null}
          {scopedSettingsFailed ? (
            <p className="status-error">{t("settings.routeView.settingsLoadError")}</p>
          ) : null}
          {!scopedSettingsLoading &&
          !scopedSettingsFailed &&
          scopedSettingsDocument === null ? (
            <p className="status-note">
              {t("settings.routeView.settingsUnavailable")}
            </p>
          ) : null}
          {activeSurface !== null && scopedSettingsDocument !== null ? (
            <section
              aria-labelledby={`settings-tab-${activeSurface.id}`}
              id="settings-tabpanel"
              role="tabpanel"
              tabIndex={-1}
            >
              {activeSurface.id === "general" ? contextConfiguration : null}
              <SettingsSurfaceContent
                onRefresh={async () => {
                  await scopedSettingsQuery.refetch({ throwOnError: true });
                }}
                connectionId={connectionId}
                accountUsage={
                  ownerView
                    ? null
                    : backendSectionQuery.data?.account_usage ?? null
                }
                backendSectionQuery={backendSectionQuery}
                document={scopedSettingsDocument}
                onSave={saveScopedSettings}
                ownerView={ownerView}
                readOnly={readOnly}
                api={api}
                surface={activeSurface}
                target={scopedSettingsTarget}
              />
            </section>
          ) : null}
          </>}
        </SplitSurfacePane>
      </SplitSurface>
    </Grid>
  );

  return <SettingsDraftRecoveryContext value={draftRecovery}>{content}</SettingsDraftRecoveryContext>;
}

/**
 * Capture settings, then the read-only board with each path inside its health
 * card. The board mounts outside any settings read: it is where a person looks
 * when that read is what failed.
 */
function DiagnosticsSurface({ document, groups, onSave, readOnly, target }: {
  document: LocalizedSettingsDocument | null;
  groups: LocalizedSettingsSurface["groups"];
  onSave: (patch: ScopedSettingsPatch) => Promise<void>;
  readOnly: boolean;
  target: ScopedSettingsTarget;
}) {
  const capture = groups.find((group) => group.id === "diagnostics-capture");
  const paths = groups.find((group) => group.id === "system-paths");
  return <SettingsSectionFrame>
    {document !== null && capture !== undefined ? <ScopedSettingsSection
      anchorId={settingsGroupAnchorId(capture.id)}
      compact
      document={document}
      fieldKeys={capture.field_keys ?? []}
      groupTitle={capture.title}
      onSave={onSave}
      readOnly={readOnly}
      saveLabel={capture.title}
      target={target}
    /> : null}
    <SystemPathsInHealthCards anchorId={settingsGroupAnchorId(paths?.id ?? "system-paths")} document={paths === undefined ? null : document}>
      <Suspense fallback={<LoadingIndicator layout="block" />}><ObservabilityRouteView /></Suspense>
    </SystemPathsInHealthCards>
  </SettingsSectionFrame>;
}

function SettingsSurfaceContent({
  connectionId,
  api,
  accountUsage,
  backendSectionQuery,
  document,
  onSave,
  onRefresh,
  ownerView,
  readOnly,
  surface,
  target,
}: {
  connectionId: string;
  api: ApiClient;
  accountUsage: Parameters<typeof ModelsSection>[0]["accountUsage"];
  backendSectionQuery: ReturnType<typeof useBackendSectionQuery>;
  document: LocalizedSettingsDocument;
  onSave: (patch: ScopedSettingsPatch) => Promise<void>;
  onRefresh: () => Promise<void>;
  ownerView: boolean;
  readOnly: boolean;
  surface: LocalizedSettingsSurface;
  target: ScopedSettingsTarget;
}) {
  const groupKinds = new Set(surface.groups.map((group) => group.kind));
  if (surface.id === "connection") {
    return (
      <SettingsSectionFrame>
        {surface.groups.map((group) => <ConnectionsGroup anchorId={settingsGroupAnchorId(group.id)} key={group.id} sectionQuery={backendSectionQuery} title={group.title} />)}
      </SettingsSectionFrame>
    );
  }
  if (
    groupKinds.has("product-updates")
    || groupKinds.has("setup-entry")
  ) {
    return (
      <GeneralSettingsSection
        backendSectionQuery={backendSectionQuery}
        document={document}
        onSave={onSave}
        scopedSettingsFailed={false}
        scopedSettingsLoading={false}
        surface={surface}
        target={target}
      />
    );
  }
  if (groupKinds.has("default-model") || groupKinds.has("model-registry")) {
    return (
      <ModelsSection
        onRefreshScopedSettings={onRefresh}
        api={api}
        accountUsage={accountUsage}
        groups={surface.groups}
        onSaveScopedSettings={onSave}
        readOnly={readOnly}
        scopedSettingsDocument={document}
        scopedSettingsTarget={target}
        showBackendBlocks={!ownerView}
      />
    );
  }
  if (groupKinds.has("add-secret") || groupKinds.has("stored-secrets")) {
    return (
      <SecretsSection
        api={api}
        connectionId={connectionId}
        groups={surface.groups}
        readOnly={readOnly}
        scopedSettingsDocument={document}
      />
    );
  }
  if (surface.id === "permissions") {
    return (
      <SettingsSectionFrame>
        <PermissionsSettings api={api} connectionId={connectionId} document={document} onSave={onSave} readOnly={readOnly} />
      </SettingsSectionFrame>
    );
  }
  if (surface.groups.every((group) => group.kind === "scoped-fields")) {
    return (
      <SettingsSectionFrame>
        {surface.groups.map((group) => (
          <ScopedSettingsSection
            anchorId={settingsGroupAnchorId(group.id)}
            collapsed={group.id === "context"}
            document={document}
            fieldKeys={group.field_keys ?? []}
            groupTitle={group.title}
            key={group.id}
            onSave={onSave}
            readOnly={readOnly}
            saveLabel={group.title}
            target={target}
          />
        ))}
      </SettingsSectionFrame>
    );
  }
  return (
    <p className="status-error">
      {t("settings.routeView.invalidCatalogGroup", {
        kind: [...groupKinds].join(", "),
        surface: surface.title,
      })}
    </p>
  );
}

function SettingsNavRail({
  activeSurfaceId,
  items,
  onSelectSurface,
  onSelectTarget,
  searchTargets,
}: {
  activeSurfaceId: string | null;
  items: readonly SettingsNavItem[];
  onSelectSurface: (surfaceId: string) => void;
  onSelectTarget: (target: SettingsSearchTarget) => void;
  searchTargets: readonly SettingsSearchTarget[];
}) {
  const [query, setQuery] = useState("");
  const [activeResultIndex, setActiveResultIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const matchingTargets = useMemo(
    () => filterSettingsSearchTargets(searchTargets, query),
    [query, searchTargets],
  );
  const searching = query.trim().length > 0;
  function selectSurface(surfaceId: string) {
    onSelectSurface(surfaceId);
  }

  function moveFocus(key: string, index: number, itemCount: number) {
    const nextIndex = nextTabIndex(key, index, itemCount, "vertical");
    if (nextIndex === null) {
      return null;
    }
    itemRefs.current[nextIndex]?.focus();
    setActiveResultIndex(nextIndex);
    return nextIndex;
  }

  function handleSurfaceKeyDown(
    event: KeyboardEvent<HTMLButtonElement>,
    index: number,
  ) {
    const nextIndex = moveFocus(event.key, index, items.length);
    if (nextIndex === null) {
      return;
    }
    event.preventDefault();
    const nextItem = items[nextIndex];
    if (nextItem !== undefined) {
      selectSurface(nextItem.id);
    }
  }

  function handleSearchKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Escape") {
      setQuery("");
      setActiveResultIndex(0);
      return;
    }
    if (!searching || matchingTargets.length === 0) {
      return;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      const target = matchingTargets[activeResultIndex];
      if (target !== undefined) {
        onSelectTarget(target);
      }
      return;
    }
    const nextIndex =
      event.key === "ArrowDown" || event.key === "Home"
        ? 0
        : event.key === "ArrowUp" || event.key === "End"
          ? matchingTargets.length - 1
          : null;
    if (nextIndex === null) {
      return;
    }
    event.preventDefault();
    setActiveResultIndex(nextIndex);
    itemRefs.current[nextIndex]?.focus();
  }

  function handleResultKeyDown(
    event: KeyboardEvent<HTMLButtonElement>,
    index: number,
    target: SettingsSearchTarget,
  ) {
    if (event.key === "Escape") {
      event.preventDefault();
      setQuery("");
      setActiveResultIndex(0);
      inputRef.current?.focus();
      return;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      onSelectTarget(target);
      return;
    }
    const nextIndex = moveFocus(event.key, index, matchingTargets.length);
    if (nextIndex !== null) {
      event.preventDefault();
    }
  }

  return (
    <SplitSurfacePane
      as="aside"
      className="settings-rail"
      flow="grid"
      gap="normal"
      kind="rail"
      label={t("settings.routeView.sectionsAriaLabel")}
    >
        <SearchField
          ariaLabel={t("settings.routeView.findSectionLabel")}
          id="settings-nav-search"
          clearAriaLabel={t("settings.routeView.clearSearch")}
          onChange={(event) => {
            setQuery(event.currentTarget.value);
            setActiveResultIndex(0);
          }}
          onClear={() => {
            setQuery("");
            setActiveResultIndex(0);
          }}
          onKeyDown={handleSearchKeyDown}
          placeholder={t("settings.routeView.searchPlaceholder")}
          inputRef={inputRef}
          value={query}
        />
      {!searching ? (
        <>
        <Grid columns="implicit" gap="tight" className="settings-category-tabs" aria-orientation="vertical" role="tablist">
          {items.map((item, itemIndex) => {
            const selected = activeSurfaceId === item.id;
            return (
                <Button
                  key={item.id}
                  aria-controls="settings-tabpanel"
                  aria-selected={selected}
                  className={`settings-nav-item${selected ? " is-active" : ""}`}
                  id={`settings-tab-${item.id}`}
                  onClick={() => selectSurface(item.id)}
                  onKeyDown={(event) => handleSurfaceKeyDown(event, itemIndex)}
                  ref={(element) => {
                    itemRefs.current[itemIndex] = element;
                  }}
                  role="tab"
                  tabIndex={selected ? 0 : -1}
                  variant="row"
                >
                  <Grid columns="single" gap="0" className="settings-nav-copy">
                    <strong>{item.label}</strong>
                  </Grid>
                </Button>
            );
          })}
        </Grid>
        </>
      ) : null}
      {searching && matchingTargets.length === 0 ? (
        <SurfaceEmptyState
          body={t("settings.routeView.noMatchingSectionsDetail")}
          icon={<MagnifyingGlass aria-hidden="true" size={20} />}
          title={t("settings.routeView.noMatchingSectionsTitle")}
        />
      ) : null}
      {searching && matchingTargets.length > 0 ? (
        <div aria-label={t("settings.routeView.sectionsAriaLabel")} role="listbox">
          {matchingTargets.map((target, targetIndex) => (
            <Button
              aria-selected={targetIndex === activeResultIndex}
              className={`settings-nav-item${targetIndex === activeResultIndex ? " is-active" : ""}`}
              key={target.id}
              onClick={() => onSelectTarget(target)}
              onFocus={() => setActiveResultIndex(targetIndex)}
              onKeyDown={(event) =>
                handleResultKeyDown(event, targetIndex, target)
              }
              ref={(element) => {
                itemRefs.current[targetIndex] = element;
              }}
              role="option"
              tabIndex={targetIndex === activeResultIndex ? 0 : -1}
              variant="row"
            >
              <Grid columns="single" gap="0" className="settings-nav-copy">
                <strong>{target.label}</strong>
                <small>{target.path.slice(0, -1).join(" / ")}</small>
              </Grid>
            </Button>
          ))}
        </div>
      ) : null}
    </SplitSurfacePane>
  );
}

