import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { useEffect, useRef, useState } from "react";
import {
  admitPluginPackageUiApiV1PluginsPackagePost,
  discoverExternalPluginCandidatesUiApiV1PluginsImportCandidatesGet,
  importExternalPluginsUiApiV1PluginsImportSelectedPost,
  inspectExternalPluginContentsUiApiV1PluginsImportContentsGet,
} from "@/generated/ui/client";
import type {
  PluginAdmissionReceipt,
  PluginExternalCandidateKind,
  PluginExternalCandidateView,
  PluginExternalCandidatesView,
  PluginExternalContentsView,
  PluginExternalImportItem,
  PluginExternalSource,
  PluginExternalSourceStatusView,
} from "@/generated/ui/schemas";
import { t } from "@/infra/i18n";
import {
  candidateKindLabelKey,
  candidateReasonLabelKey,
  candidateStatusLabelKey,
  droppedComponentLabelKey,
  keptComponentLabelKey,
} from "@/infra/i18n/domains/plugins";
import type { ApiClient } from "@/infra/platform/apiClient";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { useAction } from "@/primitives/useAction";
import { Button } from "@/primitives/Button";
import { LeafCard } from "@/primitives/LeafCard";
import { SearchField } from "@/primitives/SearchField";
import { Select } from "@/primitives/Select";
import type { SelectOption } from "@/primitives/Select";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { AppDialog } from "@/primitives/dialog/AppDialog";

// Search debounce: short enough that typing feels live, long enough that a
// fast typist does not fire one server search per keystroke. The source and
// kind filters are not debounced -- a `Select` choice is already one
// discrete event, not a stream of keystrokes.
const SEARCH_DEBOUNCE_MS = 300;

type ImportMode = "search" | "zip";
type SourceFilter = "all" | PluginExternalSource;
type KindFilter = "all" | PluginExternalCandidateKind;

export function PluginExternalImportPanel({
  onCatalogChanged,
  onClose,
  onError,
  open,
  routeApi,
}: {
  onCatalogChanged: () => Promise<void>;
  onClose: () => void;
  onError: (error: unknown | null) => void;
  open: boolean;
  routeApi: ApiClient;
}) {
  const [mode, setMode] = useState<ImportMode>("search");
  const [candidatesView, setCandidatesView] = useState<PluginExternalCandidatesView | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [searchQuery, setSearchQuery] = useState("");
  const [debouncedQuery, setDebouncedQuery] = useState("");
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>("all");
  const [kindFilter, setKindFilter] = useState<KindFilter>("all");
  const [zipFile, setZipFile] = useState<File | null>(null);
  const [resultItems, setResultItems] = useState<readonly PluginExternalImportItem[] | null>(null);
  const [loading, setLoading] = useState(false);
  const { busy: working, failure: error, run, setFailure: setError } = useAction();
  const [detail, setDetail] = useState<PluginExternalCandidateView | null>(null);
  // Search, source, and kind are all sent to the server; only the freshest
  // request's response may land, so a slow earlier search cannot overwrite a
  // faster later one.
  const latestRequestRef = useRef(0);

  async function loadCandidates(
    activeQuery: string,
    activeSource: SourceFilter,
    activeKind: KindFilter,
  ): Promise<void> {
    const requestId = ++latestRequestRef.current;
    setLoading(true);
    setError(null);
    setResultItems(null);
    setDetail(null);
    const filters = {
      query: activeQuery === "" ? undefined : activeQuery,
      source: activeSource === "all" ? undefined : activeSource,
      kind: activeKind === "all" ? undefined : activeKind,
    };
    try {
      // A partial scan answers within a short budget; while any source is
      // still pending, its finished results show and the complete scan
      // replaces them.
      const partialView = await discoverExternalPluginCandidatesUiApiV1PluginsImportCandidatesGet(
        { ...filters, partial: true },
        undefined,
        routeApi.fetch,
      );
      if (latestRequestRef.current !== requestId) {
        return;
      }
      setCandidatesView(partialView);
      setSelectedIds(new Set());
      if (!partialView.sources.some((source) => source.pending)) {
        return;
      }
      const completeView = await discoverExternalPluginCandidatesUiApiV1PluginsImportCandidatesGet(
        filters,
        undefined,
        routeApi.fetch,
      );
      if (latestRequestRef.current !== requestId) {
        return;
      }
      setCandidatesView(completeView);
      setSelectedIds((previous) => carriedSelection(previous, partialView, completeView));
    } catch (nextError) {
      if (latestRequestRef.current !== requestId) {
        return;
      }
      setError(nextError);
    } finally {
      if (latestRequestRef.current === requestId) {
        setLoading(false);
      }
    }
  }

  // Debounce the search box only: a fast typist should not fire one server
  // search per keystroke, while a `Select` choice already is one discrete event.
  useEffect(() => {
    const handle = setTimeout(() => setDebouncedQuery(searchQuery.trim()), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(handle);
  }, [searchQuery]);

  useEffect(() => {
    if (!open) {
      return;
    }
    setMode("search");
    setSearchQuery("");
    setDebouncedQuery("");
    setSourceFilter("all");
    setKindFilter("all");
    setZipFile(null);
    setResultItems(null);
  }, [open]);

  // The server already applies `query`/`source`/`kind`; re-running that same
  // filter client-side would be a second, driftable authority over the same
  // knowledge, so the candidate list rendered below is exactly this response.
  useEffect(() => {
    if (!open) {
      return;
    }
    void loadCandidates(debouncedQuery, sourceFilter, kindFilter);
  }, [open, debouncedQuery, sourceFilter, kindFilter, routeApi]);

  const candidates = candidatesView?.candidates ?? [];
  const readyIds = candidates.filter(isImportable).map((candidate) => candidate.candidate_id);
  const sourceFilterOptions: readonly SelectOption<SourceFilter>[] = [
    { label: t("plugins.externalImport.allSources"), value: "all" },
    { label: sourceLabel("claude_code"), value: "claude_code" },
    { label: sourceLabel("codex"), value: "codex" },
  ];
  const kindFilterOptions: readonly SelectOption<KindFilter>[] = [
    { label: t("plugins.externalImport.allKinds"), value: "all" },
    { label: t("plugins.externalImport.kindInstalled"), value: "installed" },
    { label: t("plugins.externalImport.kindMarketplacePackage"), value: "marketplace_package" },
  ];
  const selectedReadyCount = readyIds.filter((id) => selectedIds.has(id)).length;
  const allReadySelected = readyIds.length > 0 && selectedReadyCount === readyIds.length;

  function select(ids: readonly string[], chosen: boolean): void {
    setSelectedIds((current) => new Set(chosen ? [...current, ...ids] : [...current].filter((id) => !ids.includes(id))));
  }

  const importError = error !== null ? <FailureNote className="plugin-external-error" failure={error} /> : null;
  const importButton = (label: string, disabled: boolean, send: () => Promise<readonly PluginExternalImportItem[]>) => (
    <Button disabled={working || disabled} onClick={() => void admit(send)} size="sm" variant="primary">
      {working ? t("plugins.externalImport.importing") : label}
    </Button>
  );

  function admit(send: () => Promise<readonly PluginExternalImportItem[]>): Promise<void> {
    onError(null);
    return run(async () => {
      setResultItems(await send());
      setSelectedIds(new Set());
      await onCatalogChanged().catch(onError);
    });
  }

  async function importSelected(): Promise<readonly PluginExternalImportItem[]> {
    const response = await importExternalPluginsUiApiV1PluginsImportSelectedPost(
      { candidate_ids: [...selectedIds] },
      mutationRequestOptions(createMutationIntent({ candidateIds: [...selectedIds] })),
      routeApi.fetch,
    );
    return response.results;
  }

  async function importZip(): Promise<readonly PluginExternalImportItem[]> {
    if (zipFile === null) return [];
    const receipt = await admitPluginPackageUiApiV1PluginsPackagePost(
      { file: zipFile },
      mutationRequestOptions(createMutationIntent({ fileName: zipFile.name })),
      routeApi.fetch,
    );
    return [{ candidate_id: zipFile.name, receipt }];
  }

  function close(): void {
    setResultItems(null);
    onClose();
  }

  return (
    <>
    <AppDialog
      actions={
        <>
          <Button onClick={close} size="sm" variant="ghost">{t("plugins.externalImport.close")}</Button>
          {mode === "search"
            ? importButton(`${t("plugins.externalImport.importSelected")}${selectedIds.size ? ` (${selectedIds.size})` : ""}`, selectedIds.size === 0, importSelected)
            : importButton(t("plugins.externalImport.importZip"), zipFile === null, importZip)}
        </>
      }
      bodyClassName="plugin-external-import-dialog"
      className={`plugin-external-import-surface${detail === null ? "" : " has-detail"}`}
      heightTier="document"
      onClose={close}
      open={open && resultItems === null}
      showHeaderClose={false}
      title={t("plugins.externalImport.importTitle")}
    >
      <Row as="nav" gap="normal" aria-label={t("plugins.externalImport.importSource")} className="plugin-external-import-modes">
        {(["search", "zip"] as const).map((choice) => (
          <Button
            aria-current={mode === choice ? "page" : undefined}
            className={mode === choice ? "is-active" : undefined}
            key={choice}
            onClick={() => setMode(choice)}
            size="sm"
            variant="tab"
          >
            {t(choice === "search" ? "plugins.externalImport.searchPlugins" : "plugins.externalImport.uploadZip")}
          </Button>
        ))}
      </Row>

      {mode === "search" ? (
        <SplitSurface className="plugin-external-split" detailOpen={detail !== null}>
        <SplitSurfacePane className="plugin-external-search-view" kind="rail" label={t("plugins.externalImport.searchPlugins")}>
          <Grid columns="implicit" gap="tight" className="plugin-external-list-tools">
            <SearchField
              ariaLabel={t("plugins.externalImport.searchPlugins")}
              clearAriaLabel={t("plugins.externalImport.clearSearch")}
              onChange={(event) => setSearchQuery(event.target.value)}
              onClear={() => setSearchQuery("")}
              placeholder={t("plugins.externalImport.searchPlugins")}
              value={searchQuery}
            />
            <Select
              ariaLabel={t("plugins.externalImport.filterSource")}
              // Always exactly the three source options above; this message
              // never reaches the screen.
              emptyOptionsMessage={t("plugins.externalImport.filterSource")}
              onChange={setSourceFilter}
              options={sourceFilterOptions}
              placeholder={t("plugins.externalImport.filterSource")}
              value={sourceFilter}
            />
            <Select
              ariaLabel={t("plugins.externalImport.filterKind")}
              // Always exactly the four kind options above; this message
              // never reaches the screen.
              emptyOptionsMessage={t("plugins.externalImport.filterKind")}
              onChange={setKindFilter}
              options={kindFilterOptions}
              placeholder={t("plugins.externalImport.filterKind")}
              value={kindFilter}
            />
            <Button
              disabled={loading}
              onClick={() => void loadCandidates(debouncedQuery, sourceFilter, kindFilter)}
              size="sm"
              variant="ghost"
            >
              {loading ? t("plugins.externalImport.scanning") : t("plugins.externalImport.rescan")}
            </Button>
          </Grid>

          <Row align="start" gap="normal" className="plugin-external-status-row">
            <Row align="center" gap="tight" className="perdura-text-metadata plugin-external-source-health">
              {(candidatesView?.sources ?? []).map((source) => (
                <span
                  className={source.available || source.pending ? "is-available" : "is-unavailable"}
                  key={source.source}
                >
                  {sourceHealthLabel(source)}
                </span>
              ))}
            </Row>

            <Row align="center" gap="tight" className="perdura-text-metadata plugin-external-selection-row">
              <span>{t("plugins.externalImport.selected", { count: selectedIds.size })}</span>
              <Button
                disabled={readyIds.length === 0}
                onClick={() => select(readyIds, !allReadySelected)}
                size="sm"
                variant="ghost"
              >
                {allReadySelected
                  ? t("plugins.externalImport.clearVisible")
                  : t("plugins.externalImport.selectReady")}
              </Button>
            </Row>
          </Row>

          {importError}
          {loading && candidatesView === null ? (
            <p className="status-note">{t("plugins.externalImport.scanningCandidates")}</p>
          ) : null}
          {!loading && candidatesView !== null && candidates.length === 0 ? (
            <p className="status-note">{t("plugins.externalImport.noCandidates")}</p>
          ) : null}
          <Grid columns="single" gap="0" className="plugin-external-candidate-list">
            {candidates.map((candidate) => (
              <Grid align="center" columns="implicit" gap="normal"
                className={`plugin-external-candidate-row${detail?.candidate_id === candidate.candidate_id ? " is-open" : ""}`}
                key={candidate.candidate_id}
              >
                <input
                  aria-label={candidate.name}
                  checked={selectedIds.has(candidate.candidate_id)}
                  disabled={!isImportable(candidate)}
                  onChange={(event) => select([candidate.candidate_id], event.target.checked)}
                  type="checkbox"
                />
                <Grid as="button" align="center" columns="implicit" gap="normal"
                  aria-current={detail?.candidate_id === candidate.candidate_id ? "true" : undefined}
                  className="plugin-external-candidate-open"
                  onClick={() => setDetail(detail?.candidate_id === candidate.candidate_id ? null : candidate)}
                  type="button"
                >
                  <Grid as="span" columns="single" gap="tight" className="plugin-external-candidate-copy">
                    <Cluster as="span" wrap="nowrap" align="baseline" justify="space-between" gap="normal">
                      <strong>{candidate.display_name ?? candidate.name}</strong>
                      {candidate.version === null ? null : (
                        <span className="plugin-version">
                          {t("plugins.externalImport.candidateVersion", { version: candidate.version })}
                        </span>
                      )}
                    </Cluster>
                    {candidate.description === "" ? null : (
                      <Text role="supporting" className="plugin-external-candidate-description">{candidate.description}</Text>
                    )}
                    {candidate.reason === null || candidate.reason === undefined ? null : (
                      <span className="plugin-external-candidate-reason">
                        {t(candidateReasonLabelKey(candidate.reason))}
                      </span>
                    )}
                    <Row as="span" align="center" gap="tight" className="perdura-text-metadata plugin-external-candidate-meta">{sourceLabel(candidate.source)}</Row>
                  </Grid>
                  <Grid as="span" columns="single" gap="tight" className="plugin-external-candidate-badges">
                    <span className="plugin-external-candidate-kind badge">
                      {t(candidateKindLabelKey(candidate.kind))}
                    </span>
                    <CandidateStatus status={candidate.status} />
                  </Grid>
                </Grid>
              </Grid>
            ))}
          </Grid>
        </SplitSurfacePane>
        {detail === null ? null : (
          <PluginExternalDetail
            candidate={detail}
            key={detail.candidate_id}
            onBack={() => setDetail(null)}
            onToggle={() => select([detail.candidate_id], !selectedIds.has(detail.candidate_id))}
            routeApi={routeApi}
            selected={selectedIds.has(detail.candidate_id)}
          />
        )}
        </SplitSurface>
      ) : (
        <Grid as="section" columns="implicit" gap="normal" aria-label={t("plugins.externalImport.uploadZip")} className="plugin-external-zip-view">
          <p className="plugin-external-zip-lede">{t("plugins.externalImport.uploadLede")}</p>
          <label className="plugin-external-file-picker">
            <span className="btn btn--secondary btn--sm">{t("plugins.externalImport.chooseZip")}</span>
            <input
              accept=".zip,application/zip"
              className="plugin-external-file-input"
              onChange={(event) => {
                setZipFile(event.target.files?.[0] ?? null);
                setResultItems(null);
                setError(null);
                event.target.value = "";
              }}
              type="file"
            />
          </label>
          {zipFile !== null ? <p className="plugin-external-selected-file">{zipFile.name}</p> : null}
          {importError}
        </Grid>
      )}
    </AppDialog>
    <AppDialog
      actions={<Button onClick={close} size="sm" variant="primary">{t("plugins.externalImport.done")}</Button>}
      bodyClassName="plugin-external-results-dialog"
      className="plugin-external-import-results"
      heightTier="form"
      onClose={close}
      open={open && resultItems !== null}
      showHeaderClose={false}
      title={t("plugins.externalImport.importResultsTitle")}
    >
      {resultItems !== null ? <ImportResults results={resultItems} /> : null}
    </AppDialog>
    </>
  );
}

function ImportResults({ results }: { results: readonly PluginExternalImportItem[] }) {
  return (
    <Grid columns="implicit" gap="tight" className="plugin-external-result-list" role="status">
      {results.map((result) => (
        <LeafCard className="plugin-external-result-row" contentClassName="plugin-external-result-row-content" key={result.candidate_id} tone={result.receipt ? "done" : "danger"}>
          {result.receipt !== null && result.receipt !== undefined ? (
            <ImportReceipt receipt={result.receipt} />
          ) : (
            <>
              <strong>{result.candidate_id}</strong>
              <span className="plugin-external-error">{t("plugins.externalImport.failed")}</span>
              <FailureNote
                className="plugin-external-error"
                failure={result.error ?? t("plugins.externalImport.importFailed")}
              />
            </>
          )}
        </LeafCard>
      ))}
    </Grid>
  );
}

function ImportReceipt({ receipt }: { receipt: PluginAdmissionReceipt }) {
  const warnings = receipt.warnings ?? [];
  return (
    <Grid columns="implicit" gap="tight" className="plugin-external-result-copy" role="status">
      <strong>
        {receipt.name} {t("plugins.externalImport.candidateVersion", { version: receipt.version })}
      </strong>
      <span>
        {receipt.status === "installed"
          ? t("plugins.externalImport.imported")
          : t("plugins.externalImport.alreadyImported")}
      </span>
      {warnings.length > 0 ? (
        <Inline as="span" align="center" gap="tight" className="perdura-text-label perdura-text-semibold plugin-warning">
          {t("plugins.externalImport.normalized", { warnings: warnings.join(" ") })}
        </Inline>
      ) : null}
    </Grid>
  );
}

function sourceLabel(source: PluginExternalSource): string {
  return source === "claude_code"
    ? t("plugins.externalImport.claudeCode")
    : t("plugins.externalImport.codex");
}

// Exhaustive over every declared candidate status, `unsupported` included, so
// a new backend status is a type error here rather than a silent fallback to
// the `ready` tone.
const CANDIDATE_STATUS_TONES: Record<PluginExternalCandidateView["status"], string> = {
  ready: "is-active",
  disabled: "is-wait",
  unavailable: "is-danger",
  already_imported: "is-done",
  unsupported: "is-neutral",
  checked_at_import: "is-active",
};

// Import admits a ready candidate as it is and reads a checked-at-import
// candidate's package before admitting it.
function isImportable(candidate: PluginExternalCandidateView): boolean {
  return candidate.status === "ready" || candidate.status === "checked_at_import";
}

function sourceHealthLabel(source: PluginExternalSourceStatusView): string {
  const label = sourceLabel(source.source);
  if (source.available) {
    const count = t("plugins.externalImport.sourceCount", { count: source.installed_count, source: label });
    return source.pending ? `${count} · ${t("plugins.externalImport.scanning")}` : count;
  }
  return source.pending
    ? t("plugins.externalImport.sourcePending", { source: label })
    : t("plugins.externalImport.sourceUnavailable", { source: label });
}

// Candidate ids are signed per scan, so a selection made on the partial
// result is carried to the complete one by candidate identity.
function carriedSelection(
  selected: ReadonlySet<string>,
  previous: PluginExternalCandidatesView,
  next: PluginExternalCandidatesView,
): Set<string> {
  const selectedKeys = new Set(
    previous.candidates
      .filter((candidate) => selected.has(candidate.candidate_id))
      .map(candidateKey),
  );
  return new Set(
    next.candidates
      .filter((candidate) => isImportable(candidate) && selectedKeys.has(candidateKey(candidate)))
      .map((candidate) => candidate.candidate_id),
  );
}

function candidateKey(candidate: PluginExternalCandidateView): string {
  return JSON.stringify([candidate.source, candidate.kind, candidate.name, candidate.version]);
}

function CandidateStatus({ status }: { status: PluginExternalCandidateView["status"] }) {
  return <span className={`plugin-external-candidate-status badge ${CANDIDATE_STATUS_TONES[status]}`}>{t(candidateStatusLabelKey(status))}</span>;
}

// A plugin's facts from its marketplace entry or manifest, and, on request,
// what an import would keep. Reading the contents never imports anything.
function PluginExternalDetail({
  candidate,
  onBack,
  onToggle,
  routeApi,
  selected,
}: {
  candidate: PluginExternalCandidateView;
  onBack: () => void;
  onToggle: () => void;
  routeApi: ApiClient;
  selected: boolean;
}) {
  const [contents, setContents] = useState<PluginExternalContentsView | null>(null);
  const check = useAction();
  const checkContents = () => check.run(async () => {
    setContents(null);
    setContents(await inspectExternalPluginContentsUiApiV1PluginsImportContentsGet({ candidate_id: candidate.candidate_id }, undefined, routeApi.fetch));
  });
  const canCheck = candidate.status !== "unsupported";
  // A checked-at-import candidate states no version until its package is read.
  const knownVersion = candidate.version ?? contents?.version ?? null;
  return (
    <SplitSurfacePane
      as="aside"
      className="plugin-external-detail"
      kind="detail"
      label={t("plugins.externalImport.detailAria")}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.stopPropagation();
          onBack();
        }
      }}
    >
      <Grid align="center" columns="implicit" className="plugin-external-detail-head">
        <Button onClick={onBack} size="sm" variant="ghost">{t("plugins.externalImport.detailBack")}</Button>
        <h3>{candidate.display_name ?? candidate.name}</h3>
        <Grid as="span" columns="single" gap="tight" className="plugin-external-candidate-badges">
          <CandidateStatus status={candidate.status} />
        </Grid>
      </Grid>
      {candidate.reason === null || candidate.reason === undefined ? null : (
        <p className="plugin-external-candidate-reason">{t(candidateReasonLabelKey(candidate.reason))}</p>
      )}
      {candidate.description === "" ? null : (
        <p className="plugin-external-detail-description">{candidate.description}</p>
      )}
      <Grid as="dl" columns="single" gap="tight" className="plugin-external-detail-facts">
        <DetailFact
          label={t("plugins.externalImport.detailVersion")}
          value={knownVersion === null
            ? t("plugins.externalImport.detailVersionUnknown")
            : t("plugins.externalImport.candidateVersion", { version: knownVersion })}
        />
        <DetailFact label={t("plugins.externalImport.detailAuthor")} value={candidate.author} />
        <DetailFact label={t("plugins.externalImport.detailCategory")} value={candidate.category} />
        <DetailFact label={t("plugins.externalImport.detailOrigin")} value={sourceLabel(candidate.source)} />
        <DetailFact label={t("plugins.externalImport.detailSourcePath")} value={candidate.source_path} />
        <DetailFact label={t("plugins.externalImport.detailHomepage")} link={candidate.homepage} />
        <DetailFact label={t("plugins.externalImport.detailRepository")} link={candidate.repository} />
      </Grid>
      {canCheck ? (
        <Grid as="section" columns="implicit" gap="tight" className="plugin-external-detail-contents">
          <Cluster gap="tight">
            <Button
              disabled={check.busy}
              onClick={() => void checkContents()}
              size="sm"
              variant="secondary"
            >
              {check.busy
                ? t("plugins.externalImport.checkingContents")
                : t("plugins.externalImport.checkContents")}
            </Button>
            {contents === null && !check.busy && check.failure === null ? (
              <Text role="supporting">{t("plugins.externalImport.contentsHelp")}</Text>
            ) : null}
          </Cluster>
          {check.failure !== null ? <FailureNote className="plugin-external-error" failure={check.failure} /> : null}
          {contents !== null ? <ContentsLists view={contents} /> : null}
        </Grid>
      ) : null}
      {isImportable(candidate) ? (
        <Row justify="end" className="plugin-external-detail-actions">
          <Button onClick={onToggle} size="sm" variant="primary">
            {selected ? t("plugins.externalImport.detailDeselect") : t("plugins.externalImport.detailSelect")}
          </Button>
        </Row>
      ) : null}
    </SplitSurfacePane>
  );
}

function DetailFact({ label, link, value }: { label: string; link?: string | null; value?: string | null }) {
  const shown = link ?? value;
  if (shown === null || shown === undefined || shown === "") {
    return null;
  }
  return (
    <Grid columns="implicit" gap="tight" className="plugin-external-detail-fact">
      <dt>{label}</dt>
      <dd>
        {link === null || link === undefined ? shown : (
          <a href={link} rel="noopener noreferrer" target="_blank">{link}</a>
        )}
      </dd>
    </Grid>
  );
}

function ContentsList<Kind extends string>({ className, empty, items, kindLabel, title }: {
  className: string;
  empty: string;
  items: readonly { kind: Kind; label: string }[];
  kindLabel: (kind: Kind) => string;
  title: string;
}) {
  const kinds = [...new Set(items.map((item) => item.kind))];
  return <>
    <h4>{title}</h4>
    {kinds.length === 0 ? <Text as="p" role="supporting">{empty}</Text> : (
      <ul className={className}>
        {kinds.map((kind) => {
          const labels = items.filter((item) => item.kind === kind).map((item) => item.label);
          return (
            <li key={kind}>
              <strong>{kindLabel(kind)} · {labels.length}</strong>
              <span>{labels.join(", ")}</span>
            </li>
          );
        })}
      </ul>
    )}
  </>;
}

function ContentsLists({ view }: { view: PluginExternalContentsView }) {
  return (
    <Grid columns="implicit" gap="tight" className="plugin-external-contents" role="status">
      <ContentsList
        className="plugin-external-contents-kept"
        empty={t("plugins.externalImport.contentsNothingKept")}
        items={view.kept.map(({ kind, name }) => ({ kind, label: name }))}
        kindLabel={(kind) => t(keptComponentLabelKey(kind))}
        title={t("plugins.externalImport.contentsKept")}
      />
      <ContentsList
        className="plugin-external-contents-dropped"
        empty={t("plugins.externalImport.contentsNothingDropped")}
        items={view.dropped.map(({ kind, location }) => ({ kind, label: location }))}
        kindLabel={(kind) => t(droppedComponentLabelKey(kind))}
        title={t("plugins.externalImport.contentsDropped")}
      />
    </Grid>
  );
}
