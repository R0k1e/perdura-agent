import { Cluster, Grid, Inline, Row } from "@/primitives/StyleUtilities";
import { CaretLeft, CaretRight, Plus, Trash } from "@phosphor-icons/react";
import { useQuery } from "@tanstack/react-query";
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import type { ApiClient } from "@/infra/platform/apiClient";
import {
  readRuntimeModelPriceEndpointUiApiV1RuntimeModelPriceGet,
  readRuntimeProviderModelsEndpointUiApiV1RuntimeProviderModelsGet,
} from "@/generated/ui/client";
import type {
  DashboardProviderModelsViewOutput,
  ProviderTestResponse,
  ProviderDescriptor,
} from "@/generated/ui/schemas";
import { modelDiscoveryNotice } from "@/infra/modelDiscoveryNotice";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { queryKeys } from "@/infra/query/keys";
import { Combobox } from "@/primitives/Combobox";
import { HelpMark } from "@/primitives/HelpMark";
import { Select } from "@/primitives/Select";
import { Button } from "@/primitives/Button";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { t } from "@/infra/i18n/t";
import type { ModelRegistryDraft } from "./modelRegistryDraft";
import { displayModelLabel } from "./modelRegistryDraft";
import { draftWithProvider, providerDetailForName } from "./modelRegistryMappers";
import { providerDisplayName, subscriptionLabel } from "./subscriptionImport";
import { hint, whenTruncated } from "@/primitives/tooltip";

// A probe that answered reports its own verdict; a probe whose request never
// arrived reports the failure instead. Folding both into one string would let a
// transport failure masquerade as the provider's answer.
export type ModelTestResult =
  | { readonly kind: "answered"; readonly response: ProviderTestResponse; readonly signature: string }
  | { readonly kind: "failed"; readonly failure: unknown; readonly signature: string };

/** A model's standing in the list: ready to run, or still owing something. */
export type ModelListStatus = "ready" | "attention";

/**
 * Master-detail editing of the Instance's model registry. The list is the
 * connected models and a way to add one; the detail leads with what a person
 * changes most, and every other field stays editable under Advanced.
 *
 * The stylesheet places list and detail side by side when the editor's own
 * area fits both, and otherwise shows one level at a time: the list, or the
 * detail a row or Add opened, with a way back. Which level shows is the reader's
 * place, kept here; whether the levels stack is the layout's alone.
 */
export function ModelRegistryEditor({
  adding = false,
  addPane,
  api,
  authSignedIn = false,
  defaultModelId,
  detailContent,
  detailToolbar,
  duplicateNames,
  emptyTitle,
  listFooter,
  modelStatus,
  models,
  onAdd,
  onChange,
  onCommit,
  onSelect,
  providerDetails,
  providerOptions,
  renderListMeta,
  selectedModelIndex,
}: {
  adding?: boolean;
  /** The right pane while adding; absent, the list offers no add row. */
  addPane?: ReactNode;
  api: ApiClient;
  /** Whether the selected model's local login is known to work. */
  authSignedIn?: boolean;
  defaultModelId?: string;
  detailContent?: ReactNode;
  detailToolbar?: ReactNode;
  duplicateNames: ReadonlySet<string>;
  emptyTitle: string;
  listFooter?: ReactNode;
  modelStatus?: (model: ModelRegistryDraft) => ModelListStatus;
  models: readonly ModelRegistryDraft[];
  onAdd: () => void;
  onChange: (
    index: number,
    updater: (model: ModelRegistryDraft) => ModelRegistryDraft,
  ) => void;
  onCommit?: () => void;
  onSelect: (index: number) => void;
  providerDetails: readonly ProviderDescriptor[];
  providerOptions: readonly string[];
  renderListMeta: (model: ModelRegistryDraft) => string;
  selectedModelIndex: number;
}) {
  const selectedModel = models[selectedModelIndex] ?? models[0] ?? null;
  const selectedProviderDetail =
    selectedModel === null ? null : providerDetailForName(providerDetails, selectedModel.protocol);
  const showsApiKey = selectedProviderDetail?.requires_api_key ?? true;
  const defaultApiBase = selectedProviderDetail?.default_api_base_url?.trim() ?? "";

  const selectedProvider = selectedModel?.protocol.trim() ?? "";
  const selectedAuthFile = selectedModel?.auth_file.trim() || undefined;
  const modelCandidatesQuery = useQuery({
    queryKey: queryKeys.providerModels(api.rootUrl(), selectedProvider, selectedAuthFile),
    queryFn: ({ signal }) =>
      readRuntimeProviderModelsEndpointUiApiV1RuntimeProviderModelsGet(
        { provider: selectedProvider, auth_file: selectedAuthFile },
        { signal },
        api.fetch,
      ),
    enabled: selectedProvider.length > 0,
    staleTime: 5 * 60 * 1000,
  });
  const selectedModelName = selectedModel?.model_name.trim() ?? "";
  // What the bundled price table holds for this model name; a subscription
  // model is priced at its equivalent API model, which the Host resolves.
  const modelPriceQuery = useQuery({
    queryKey: queryKeys.modelPrice(api.rootUrl(), selectedProvider, selectedModelName),
    queryFn: ({ signal }) =>
      readRuntimeModelPriceEndpointUiApiV1RuntimeModelPriceGet(
        { provider: selectedProvider, model_name: selectedModelName },
        { signal },
        api.fetch,
      ),
    enabled: selectedProvider.length > 0 && selectedModelName.length > 0,
    staleTime: 5 * 60 * 1000,
  });
  const catalogPrice = modelPriceQuery.data?.price ?? null;
  // A subscription model with no stored price starts at the table price, once
  // per model name, so saving stores what the fields show and a price the
  // person clears or changes afterwards is left alone.
  const prefilledFor = useRef<string | null>(null);
  const selectedModelId = selectedModel?.id ?? "";
  const unpriced =
    selectedModel !== null &&
    selectedModel.input_price_per_1m === 0 &&
    selectedModel.output_price_per_1m === 0;
  useEffect(() => {
    if (showsApiKey || catalogPrice === null || !unpriced) {
      return;
    }
    const key = `${selectedModelId}\n${selectedModelName}`;
    if (prefilledFor.current === key) {
      return;
    }
    prefilledFor.current = key;
    onChange(selectedModelIndex, (model) =>
      model.input_price_per_1m === 0 && model.output_price_per_1m === 0
        ? {
            ...model,
            input_price_per_1m: catalogPrice.input_per_1m,
            output_price_per_1m: catalogPrice.output_per_1m,
          }
        : model,
    );
  }, [catalogPrice, onChange, selectedModelId, selectedModelIndex, selectedModelName, showsApiKey, unpriced]);
  const modelCandidates = modelCandidatesQuery.data?.models ?? [];
  const modelCandidatesNotice = providerModelsNotice(modelCandidatesQuery.data);
  const selectedModelCandidate = modelCandidates.find(
    (candidate) => candidate.model_name === selectedModel?.model_name,
  );
  const discoveredEfforts = selectedModelCandidate?.supported_efforts ?? [];
  const reasoningEffortHint = modelCandidatesQuery.isPending
    ? t("modelRegistry.editor.reasoningEffortDiscovering")
    : selectedModelCandidate === undefined
      ? t("modelRegistry.editor.reasoningEffortModelNotFound")
      : discoveredEfforts.length === 0
        ? t("modelRegistry.editor.reasoningEffortUnavailable")
        : null;
  // A saved effort the provider no longer reports stays in the list.
  const savedEffort = selectedModel?.reasoning_effort ?? null;
  const reasoningEfforts = savedEffort === null || discoveredEfforts.includes(savedEffort)
    ? discoveredEfforts
    : [savedEffort, ...discoveredEfforts];

  function change(patch: Partial<ModelRegistryDraft>): void {
    onChange(selectedModelIndex, (model) => ({ ...model, ...patch }));
  }
  /** A change that is final at once, unlike typing, which commits on blur. */
  function choose(patch: Partial<ModelRegistryDraft>): void {
    change(patch);
    onCommit?.();
  }

  const [detailOpen, setDetailOpen] = useState(false);
  const listRef = useRef<HTMLDivElement>(null);
  const backRef = useRef<HTMLButtonElement>(null);
  // Moving between levels moves focus with the reader: to the detail's heading
  // on entering it, to the row it was opened from on returning. Side by side,
  // the list stays in view and a chosen row keeps focus.
  const pendingFocus = useRef<"detail" | "list" | null>(null);
  useLayoutEffect(() => {
    const target = pendingFocus.current;
    pendingFocus.current = null;
    const rail = listRef.current?.closest<HTMLElement>(".rail-detail-pane--rail");
    if (target === "detail") {
      if (rail == null || getComputedStyle(rail).display !== "none") return;
      backRef.current?.parentElement?.querySelector<HTMLElement>("h2, h3")?.focus();
    } else if (target === "list") {
      rail?.querySelector<HTMLElement>(".settings-model-list-item[aria-current='true'], .settings-model-add.is-selected")?.focus();
    }
  });
  function openDetail(): void {
    pendingFocus.current = "detail";
    setDetailOpen(true);
  }

  return (
    <SplitSurface className="settings-model-editor" compactMode="master-detail" detailOpen={detailOpen}>
      <SplitSurfacePane as="aside" className="settings-model-list-rail" kind="rail" flow="grid" gap="loose">
        <Grid columns="single" gap="0" ref={listRef}>
          <Cluster wrap="nowrap" justify="space-between" gap="0" className="perdura-text-metadata perdura-text-semibold settings-model-list-heading">
            <span>{t("settings.modelsSection.modelsHeading")}</span>
            {addPane === undefined ? null : (
              <Button
                aria-current={adding ? "true" : undefined}
                className={`settings-model-add${adding ? " is-selected" : ""}`}
                onClick={() => { onAdd(); openDetail(); }}
                size="sm"
                variant="ghost"
              >
                <Plus aria-hidden="true" size={12} weight="bold" />
                {t("settings.modelsSection.addShort")}
              </Button>
            )}
          </Cluster>
          <Grid columns="single" gap="tight" className="settings-model-list">
            {models.length === 0 ? (
              <Grid columns="implicit" gap="tight" className="settings-empty-note">
                <strong>{emptyTitle}</strong>
              </Grid>
            ) : null}
            {models.map((model, index) => {
              const label = displayModelLabel(model, duplicateNames);
              return (
                <Button
                  aria-current={!adding && index === selectedModelIndex ? "true" : undefined}
                  className={`settings-model-list-item${!adding && index === selectedModelIndex ? " is-selected" : ""}`}
                  key={model.id}
                  onClick={() => { onSelect(index); openDetail(); }}
                  variant="row"
                >
                  <span aria-hidden="true" className={`settings-model-status is-${modelStatus?.(model) ?? "ready"}`} />
                  <Grid as="span" columns="single" gap="0" className="settings-model-list-copy">
                    <Cluster as="span" gap="tight" className="settings-model-list-title">
                      <strong {...whenTruncated()}>{label}</strong>
                      {defaultModelId !== undefined && model.model_id === defaultModelId ? <span className="settings-model-default-badge">{t("modelRegistry.editor.defaultBadge")}</span> : null}
                    </Cluster>
                    <small>{renderListMeta(model)}</small>
                  </Grid>
                  <CaretRight aria-hidden="true" className="settings-model-list-chevron" size={16} />
                </Button>
              );
            })}
          </Grid>
        </Grid>
        {listFooter}
      </SplitSurfacePane>
      <SplitSurfacePane className="settings-model-detail" kind="detail" flow="grid" gap="normal">
        <Button className="settings-model-back" ref={backRef} onClick={() => { pendingFocus.current = "list"; setDetailOpen(false); }} size="sm" variant="ghost">
          <CaretLeft aria-hidden="true" size={16} />
          {t("settings.modelsSection.modelsHeading")}
        </Button>
        {adding ? addPane : selectedModel === null ? (
          <Grid columns="implicit" gap="tight" className="settings-empty-note">
            <strong>{t("modelRegistry.editor.emptySelectionTitle")}</strong>
            <small>{t("modelRegistry.editor.emptySelectionDetail")}</small>
          </Grid>
        ) : (
          <>
            {detailToolbar ? <Row as="header" align="center" gap="normal" className="settings-model-detail-head">{detailToolbar}</Row> : null}
            {modelCandidatesNotice === null ? null : <FailureNote className="settings-model-detail-notice" failure={modelCandidatesNotice} />}
            {detailContent}
            <Grid columns="implicit" gap="tight" className="settings-model-fields">
              <MiniField as="div" help={t("modelRegistry.editor.modelIdHelp")} label={t("modelRegistry.editor.modelIdLabel")}>
                <CommitTextField
                  ariaLabel={t("modelRegistry.editor.modelIdLabel")}
                  onChange={(model_id) => change({ model_id })}
                  onCommit={onCommit}
                  value={selectedModel.model_id}
                />
              </MiniField>
              <MiniField as="div" help={t("modelRegistry.connect.modelHelp")} label={t("modelRegistry.connect.modelLabel")}>
                {/* A standard combobox: opening it lists every candidate the provider
                    returned with the current one highlighted; only typing narrows it.
                    The name stays free text sent to the provider, since discovery is
                    never promised to be exhaustive, so a typed name is accepted. */}
                <Combobox
                  allowCustom
                  ariaLabel={t("modelRegistry.editor.modelNameAriaLabel")}
                  emptyMessage={t("modelRegistry.editor.modelNameEmpty")}
                  errorMessage={modelCandidatesNotice}
                  loading={modelCandidatesQuery.isPending && selectedProvider.length > 0}
                  loadingMessage={t("modelRegistry.editor.modelNameLoading")}
                  onSubmit={onCommit}
                  onChange={(model_name) => change({ model_name })}
                  options={modelCandidates.map((candidate) => ({
                    label: candidate.display_name ?? candidate.model_name,
                    value: candidate.model_name,
                  }))}
                  placeholder={t("modelRegistry.editor.modelNamePlaceholder")}
                  toggleLabel={t("modelRegistry.editor.modelNameToggle")}
                  useCustomLabel={(value) => t("modelRegistry.editor.modelNameUseCustom", { value })}
                  value={selectedModel.model_name}
                />
              </MiniField>
              {showsApiKey ? (
                <MiniField label={t("modelRegistry.editor.apiKeyLabel")}>
                  <CommitTextField
                    ariaLabel={t("modelRegistry.editor.apiKeyLabel")}
                    onChange={(api_key) => change({ api_key })}
                    onCommit={onCommit}
                    placeholder={t(selectedModel.api_key_ref ? "modelRegistry.editor.apiKeyPlaceholder" : "modelRegistry.editor.apiKeyPaste")}
                    type="password"
                    value={selectedModel.api_key}
                  />
                  {selectedModel.api_key_ref ? <small className="settings-hint">{t("settings.modelsSection.storedKey", { ref: selectedModel.api_key_ref })}</small> : null}
                </MiniField>
              ) : (
                <MiniField as="div" label={t("modelRegistry.editor.authLabel")}>
                  <Cluster as="p" gap="normal" className="settings-model-auth">
                    {selectedProviderDetail === null ? providerDisplayName(selectedModel.protocol) : subscriptionLabel(selectedProviderDetail)}
                    {authSignedIn ? <span className="status-ok">{t("modelRegistry.editor.signedIn")}</span> : null}
                  </Cluster>
                </MiniField>
              )}
              <MiniField label={t("modelRegistry.editor.contextWindowLabel")}>
                <NumberField onChange={(context_window) => change({ context_window })} onCommit={onCommit} value={selectedModel.context_window} />
              </MiniField>
              <MiniField label={t("modelRegistry.editor.reasoningEffortLabel")}>
                <Select
                  ariaLabel={t("modelRegistry.editor.reasoningEffortLabel")}
                  disabled={selectedModelCandidate === undefined || reasoningEfforts.length === 0}
                  // The default option keeps this list non-empty even when discovery
                  // reports zero efforts, so this string never reaches the screen.
                  emptyOptionsMessage={t("modelRegistry.editor.reasoningEffortDefault")}
                  onChange={(next) => choose({ reasoning_effort: next === "" ? null : next })}
                  options={[
                    { label: t("modelRegistry.editor.reasoningEffortDefault"), value: "" as const },
                    ...reasoningEfforts.map((effort) => ({ label: effort, value: effort })),
                  ]}
                  placeholder={t("modelRegistry.editor.reasoningEffortDefault")}
                  value={selectedModel.reasoning_effort ?? ""}
                />
                {reasoningEffortHint !== null ? <small className="settings-hint">{reasoningEffortHint}</small> : null}
              </MiniField>
            </Grid>
            <DisclosurePanel className="settings-model-advanced" summary={<span>{t("modelRegistry.editor.advancedSettings")}</span>}>
              <Grid columns="implicit" gap="tight" className="settings-model-fields">
                <MiniField label={t("modelRegistry.editor.providerLabel")}>
                  <Select
                    ariaLabel={t("modelRegistry.editor.providerLabel")}
                    emptyOptionsMessage={t("modelRegistry.editor.noProvidersConfigured")}
                    onChange={(provider) => {
                      onChange(selectedModelIndex, (model) => draftWithProvider(model, provider, providerDetails));
                      onCommit?.();
                    }}
                    options={providerOptions.map((option) => ({
                      label: providerDisplayName(option),
                      value: option,
                    }))}
                    placeholder={t("modelRegistry.editor.selectProviderPlaceholder")}
                    value={selectedModel.protocol === "" ? null : selectedModel.protocol}
                  />
                </MiniField>
                {showsApiKey ? (
                  <MiniField label={t("modelRegistry.editor.apiBaseLabel")}>
                    <CommitTextField
                      ariaLabel={t("modelRegistry.editor.apiBaseLabel")}
                      onChange={(api_base) => change({ api_base })}
                      onCommit={onCommit}
                      placeholder={defaultApiBase || t("modelRegistry.editor.apiBasePlaceholder")}
                      value={selectedModel.api_base}
                    />
                    {defaultApiBase ? <small className="settings-hint">{t("modelRegistry.editor.apiBaseDefaultHint", { apiBase: defaultApiBase })}</small> : null}
                  </MiniField>
                ) : (
                  <MiniField as="div" help={t("modelRegistry.editor.authFileHelp")} label={t("modelRegistry.editor.authFileLabel")}>
                    <CommitTextField
                      ariaLabel={t("modelRegistry.editor.authFileLabel")}
                      onChange={(auth_file) => change({ auth_file })}
                      onCommit={onCommit}
                      placeholder={authFilePlaceholder(modelCandidatesQuery.data)}
                      value={selectedModel.auth_file}
                    />
                  </MiniField>
                )}
                <MiniField as="div" help={t("modelRegistry.editor.capabilityUnspecifiedHint")} label={t("modelRegistry.editor.inputTypesLabel")}>
                  <Row gap="tight" className="settings-model-capabilities">
                    {([
                      ["supports_image_input", "modelRegistry.editor.supportsImageInputLabel"],
                      ["supports_pdf_input", "modelRegistry.editor.supportsPdfInputLabel"],
                      ["supports_audio_input", "modelRegistry.editor.supportsAudioInputLabel"],
                      ["supports_video_input", "modelRegistry.editor.supportsVideoInputLabel"],
                    ] as const).map(([field, label]) => (
                      <CapabilityChip key={field} label={t(label)} onChange={(value) => choose({ [field]: value })} value={selectedModel[field]} />
                    ))}
                  </Row>
                </MiniField>
                <MiniField as="div" help={t("modelRegistry.editor.priceHelp")} label={t("modelRegistry.editor.pricingHeading")}>
                  {/* An API-key model is costed from the bundled price table, so its
                      price is shown, not asked for. */}
                  <Row gap="normal" className="settings-model-price-pair">
                    {([
                      ["input_price_per_1m", "input_per_1m", "modelRegistry.editor.inputPriceLabel"],
                      ["output_price_per_1m", "output_per_1m", "modelRegistry.editor.outputPriceLabel"],
                    ] as const).map(([field, listed, label]) => showsApiKey && catalogPrice === null ? null : (
                      <label key={field}><span>{t(label)}</span>
                        {showsApiKey && catalogPrice !== null
                          ? <output className="settings-model-price-value">{formatPrice(catalogPrice[listed])}</output>
                          : <NumberField onChange={(value) => change({ [field]: value })} onCommit={onCommit} value={selectedModel[field]} />}
                      </label>
                    ))}
                  </Row>
                  {modelPriceQuery.data === undefined ? null : (
                    <small className="settings-hint">
                      {t(showsApiKey
                        ? catalogPrice === null ? "modelRegistry.editor.priceUnknown" : "modelRegistry.editor.priceAutomatic"
                        : catalogPrice === null ? "modelRegistry.editor.priceNotEstimated" : "modelRegistry.editor.priceEstimated")}
                    </small>
                  )}
                </MiniField>
                <MiniField as="div" label={t("modelRegistry.editor.streamResponsesLabel")}>
                  <Inline as="label" className="settings-switch">
                    <input
                      aria-label={t("modelRegistry.editor.streamResponsesLabel")}
                      checked={selectedModel.stream}
                      onChange={(event) => choose({ stream: event.target.checked })}
                      role="switch"
                      type="checkbox"
                    />
                    <span aria-hidden="true" />
                  </Inline>
                </MiniField>
                <MiniField as="div" help={t("modelRegistry.editor.argumentsHint")} label={t("modelRegistry.editor.argumentsHeading")}>
                  <KeyValueEditor onChange={(args) => change({ args })} onCommit={onCommit} value={selectedModel.args} />
                </MiniField>
              </Grid>
            </DisclosurePanel>
          </>
        )}
      </SplitSurfacePane>
    </SplitSurface>
  );
}

function formatPrice(perMillion: number): string {
  return `$${Number(perMillion.toFixed(4))}`;
}

/** Names where the Host reads the default login, so a blank field says what blank means. */
function authFilePlaceholder(view: DashboardProviderModelsViewOutput | undefined): string {
  if (view?.default_auth_source === "keychain") {
    return t("modelRegistry.editor.authFilePlaceholderKeychain");
  }
  if (view?.default_auth_source === "file" && view.default_auth_path) {
    return view.default_auth_path;
  }
  return t("modelRegistry.editor.authFilePlaceholder");
}

function providerModelsNotice(
  view: DashboardProviderModelsViewOutput | undefined,
): string | null {
  if (view === undefined) {
    return null;
  }
  return modelDiscoveryNotice({
    error: view.error ?? null,
    errorCode: view.error_code ?? null,
  });
}

const NEXT_CAPABILITY: ReadonlyMap<boolean | null, boolean | null> = new Map([[null, true], [true, false], [false, null]]);

/** One input type: left to the provider's capabilities, stated as accepted, or stated as refused. */
function CapabilityChip({ label, onChange, value }: {
  label: string;
  onChange: (value: boolean | null) => void;
  value: boolean | null;
}) {
  const stateLabel = t(value === null ? "modelRegistry.editor.capabilityUnspecified" : value ? "modelRegistry.editor.capabilityYes" : "modelRegistry.editor.capabilityNo");
  return (
    <Button
      aria-label={`${label}: ${stateLabel}`}
      className={`settings-model-capability is-${value === null ? "unspecified" : value ? "yes" : "no"}`}
      onClick={() => onChange(NEXT_CAPABILITY.get(value) ?? null)}
      {...hint(stateLabel)}
      variant="row"
    >
      {label}
    </Button>
  );
}

function MiniField({
  as: Element = "label",
  children,
  help,
  label,
}: {
  as?: "div" | "label";
  children: ReactNode;
  /** What the field is for, behind a help mark. */
  help?: string;
  label: string;
}) {
  return (
    <Element className="settings-mini-field">
      <span>{label}<HelpMark text={help} /></span>
      <Grid columns="implicit" gap="tight" className="settings-mini-field-control">{children}</Grid>
    </Element>
  );
}

function CommitTextField({
  ariaLabel,
  onChange,
  onCommit,
  placeholder,
  type = "text",
  value,
}: {
  ariaLabel?: string;
  onChange: (value: string) => void;
  onCommit?: () => void;
  placeholder?: string;
  type?: "password" | "text";
  value: string;
}) {
  return (
    <input
      aria-label={ariaLabel}
      className="field"
      onChange={(event) => onChange(event.target.value)}
      onBlur={() => onCommit?.()}
      placeholder={placeholder}
      type={type}
      value={value}
    />
  );
}

function NumberField({
  onChange,
  onCommit,
  value,
}: {
  onChange: (value: number) => void;
  onCommit?: () => void;
  value: number;
}) {
  return (
    <input
      className="field"
      onChange={(event) => onChange(Number(event.target.value))}
      onBlur={() => onCommit?.()}
      type="number"
      value={value}
    />
  );
}

function KeyValueEditor({
  onChange,
  onCommit,
  value,
}: {
  onChange: (value: Record<string, string>) => void;
  onCommit?: () => void;
  value: Record<string, string>;
}) {
  const entries = Object.entries(value);
  const replace = (index: number, ...next: [string, string][]) => onChange(Object.fromEntries(entries.flatMap((entry, at) => at === index ? next : [entry])));
  return (
    <Grid columns="single" gap="normal" className="settings-list-editor">
      {entries.map(([key, itemValue], index) => (
        <Grid columns="implicit" gap="normal" className="settings-kv-row" key={`${index}:${key}`}>
          <CommitTextField onChange={(nextKey) => replace(index, [nextKey, itemValue])} onCommit={onCommit} value={key} />
          <CommitTextField onChange={(nextValue) => replace(index, [key, nextValue])} onCommit={onCommit} value={itemValue} />
          <Button onClick={() => { replace(index); onCommit?.(); }}>
            <Trash size={15} />
          </Button>
        </Grid>
      ))}
      <Button
        onClick={() => {
          onChange({ ...value, "": "" });
          onCommit?.();
        }}
        size="sm"
        variant="secondary"
      >
        {t("modelRegistry.editor.addParameter")}
      </Button>
    </Grid>
  );
}
