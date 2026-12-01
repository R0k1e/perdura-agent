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
import type { SelectOption } from "@/primitives/Select";
import { Button } from "@/primitives/Button";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { t } from "@/infra/i18n/t";
import type { ModelRegistryDraft } from "./modelRegistryDraft";
import { displayModelLabel } from "./modelRegistryDraft";
import { parseReasoningEffort, providerDetailForName } from "./modelRegistryMappers";
import { providerDisplayName, subscriptionLabel } from "./subscriptionImport";
import { hint, whenTruncated } from "@/primitives/tooltip";

// A probe that answered reports its own verdict; a probe whose request never
// arrived reports the failure instead. Folding both into one string would let a
// transport failure masquerade as the provider's answer.
export type ModelTestResult =
  | { readonly kind: "answered"; readonly response: ProviderTestResponse; readonly signature: string }
  | { readonly kind: "failed"; readonly failure: unknown; readonly signature: string };

export type ModelRegistryToolbarOption = {
  label: string;
  value: string;
};

export function ModelRegistryToolbar({
  defaultModelDetail,
  defaultModelLabel,
  defaultModelOptions,
  defaultModelValue,
  onDefaultModelChange,
}: {
  defaultModelDetail?: ReactNode;
  defaultModelLabel: string;
  defaultModelOptions: readonly ModelRegistryToolbarOption[];
  defaultModelValue: string;
  onDefaultModelChange: (value: string) => void;
}) {
  const options: readonly SelectOption<string>[] = defaultModelOptions.map((option) => ({
    label: option.label,
    value: option.value,
  }));
  return (
    <Grid columns="implicit" gap="loose" className="model-registry-detail-toolbar">
      <Grid columns="single" gap="tight" className="model-registry-default-field">
        <Grid as="label" align="center" columns="implicit" gap="normal" className="model-registry-default-control">
          <span>{defaultModelLabel}</span>
          <Select
            // `defaultModelOptions` is always the caller's full registered-model
            // list, so it is empty only when there are no models at all — a state
            // the caller (ModelsSection) never renders this toolbar in.
            ariaLabel={defaultModelLabel}
            emptyOptionsMessage={defaultModelLabel}
            onChange={onDefaultModelChange}
            options={options}
            placeholder={defaultModelLabel}
            value={defaultModelValue}
          />
        </Grid>
        {defaultModelDetail ? (
          <Cluster wrap="nowrap" gap="tight">{defaultModelDetail}</Cluster>
        ) : null}
      </Grid>
    </Grid>
  );
}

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
  emptyDetail,
  emptyTitle,
  listFooter,
  modelStatus,
  models,
  onAdd,
  onChange,
  onProviderChange,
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
  emptyDetail: string;
  emptyTitle: string;
  listFooter?: ReactNode;
  modelStatus?: (model: ModelRegistryDraft) => ModelListStatus;
  models: readonly ModelRegistryDraft[];
  onAdd: () => void;
  onChange: (
    index: number,
    updater: (model: ModelRegistryDraft) => ModelRegistryDraft,
  ) => void;
  onProviderChange?: (
    model: ModelRegistryDraft,
    nextProvider: string,
    providerDetail: ProviderDescriptor | null,
  ) => ModelRegistryDraft;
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
  const catalogPriceSettled = modelPriceQuery.data !== undefined;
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
  const defaultAuthPlaceholder = authFilePlaceholder(modelCandidatesQuery.data);
  const modelCandidates = modelCandidatesQuery.data?.models ?? [];
  const modelCandidatesNotice = providerModelsNotice(modelCandidatesQuery.data);
  const selectedModelEfforts =
    modelCandidates.find((candidate) => candidate.model_name === selectedModel?.model_name)
      ?.supported_efforts ?? [];
  const selectedModelCandidate = modelCandidates.find(
    (candidate) => candidate.model_name === selectedModel?.model_name,
  );
  const reasoningEffortHint = modelCandidatesQuery.isPending
    ? t("modelRegistry.editor.reasoningEffortDiscovering")
    : selectedModelCandidate === undefined
      ? t("modelRegistry.editor.reasoningEffortModelNotFound")
      : selectedModelEfforts.length === 0
        ? t("modelRegistry.editor.reasoningEffortUnavailable")
        : null;
  const reasoningEffortOptions = selectedModelEfforts.includes(
    selectedModel?.reasoning_effort ?? "low",
  )
    ? selectedModelEfforts
    : selectedModel?.reasoning_effort === null || selectedModel?.reasoning_effort === undefined
      ? selectedModelEfforts
      : [selectedModel.reasoning_effort, ...selectedModelEfforts];

  // The fields of the selected model, stated once.
  function modelFields(selectedModel: ModelRegistryDraft) {
    return {
      modelId: (
      <MiniField
        as="div"
        help={t("modelRegistry.editor.modelIdHelp")}
        label={t("modelRegistry.editor.modelIdLabel")}
        value={(
          <CommitTextField
            ariaLabel={t("modelRegistry.editor.modelIdLabel")}
            onChange={(value) =>
              onChange(selectedModelIndex, (model) => ({ ...model, model_id: value }))
            }
            onCommit={onCommit}
            value={selectedModel.model_id}
          />
        )}
      />
      ),
      modelName: (
      <MiniField
        as="div"
        help={t("modelRegistry.connect.modelHelp")}
        label={t("modelRegistry.connect.modelLabel")}
        value={(
          // A standard combobox: opening it lists every candidate the provider
          // returned with the current one highlighted; only typing narrows it.
          // The name stays free text sent to the provider, since discovery is
          // never promised to be exhaustive, so a typed name is accepted.
          <Combobox
            allowCustom
            ariaLabel={t("modelRegistry.editor.modelNameAriaLabel")}
            emptyMessage={t("modelRegistry.editor.modelNameEmpty")}
            errorMessage={modelCandidatesNotice}
            loading={modelCandidatesQuery.isPending && selectedProvider.length > 0}
            loadingMessage={t("modelRegistry.editor.modelNameLoading")}
            onSubmit={onCommit}
            onChange={(value) => onChange(selectedModelIndex, (model) => ({ ...model, model_name: value }))}
            options={modelCandidates.map((candidate) => ({
              label: candidate.display_name ?? candidate.model_name,
              value: candidate.model_name,
            }))}
            placeholder={t("modelRegistry.editor.modelNamePlaceholder")}
            toggleLabel={t("modelRegistry.editor.modelNameToggle")}
            useCustomLabel={(value) => t("modelRegistry.editor.modelNameUseCustom", { value })}
            value={selectedModel.model_name}
          />
        )}
      />
      ),
      provider: (
      <MiniField
        label={t("modelRegistry.editor.providerLabel")}
        value={(
          <Select
            ariaLabel={t("modelRegistry.editor.providerLabel")}
            emptyOptionsMessage={t("modelRegistry.editor.noProvidersConfigured")}
            onChange={(nextProvider) => {
              onChange(selectedModelIndex, (model) => {
                if (onProviderChange !== undefined) {
                  return onProviderChange(
                    model,
                    nextProvider,
                    providerDetailForName(providerDetails, nextProvider),
                  );
                }
                return {
                  ...model,
                  protocol: nextProvider,
                };
              });
              onCommit?.();
            }}
            options={providerOptions.map((option) => ({
              label: providerDisplayName(option),
              value: option,
            }))}
            placeholder={t("modelRegistry.editor.selectProviderPlaceholder")}
            value={selectedModel.protocol === "" ? null : selectedModel.protocol}
          />
        )}
      />
      ),
      apiBase: (
      <MiniField
        label={t("modelRegistry.editor.apiBaseLabel")}
        value={(
          <>
            <CommitTextField
              ariaLabel={t("modelRegistry.editor.apiBaseLabel")}
              onChange={(value) =>
                onChange(selectedModelIndex, (model) => ({
                  ...model,
                  api_base: value,
                }))
              }
              onCommit={onCommit}
              placeholder={
                defaultApiBase
                  ? defaultApiBase
                  : t("modelRegistry.editor.apiBasePlaceholder")
              }
              value={selectedModel.api_base}
            />
            {defaultApiBase ? (
              <small className="settings-hint">
                {t("modelRegistry.editor.apiBaseDefaultHint", {
                  apiBase: defaultApiBase,
                })}
              </small>
            ) : null}
          </>
        )}
      />
      ),
      apiKey: (
      <MiniField
        label={t("modelRegistry.editor.apiKeyLabel")}
        value={(
          <>
          <CommitTextField
            ariaLabel={t("modelRegistry.editor.apiKeyLabel")}
            onChange={(value) =>
              onChange(selectedModelIndex, (model) => ({ ...model, api_key: value }))
            }
            onCommit={onCommit}
            placeholder={t(selectedModel.api_key_ref ? "modelRegistry.editor.apiKeyPlaceholder" : "modelRegistry.editor.apiKeyPaste")}
            type="password"
            value={selectedModel.api_key}
          />
          {selectedModel.api_key_ref ? <small className="settings-hint">{t("settings.modelsSection.storedKey", { ref: selectedModel.api_key_ref })}</small> : null}
          </>
        )}
      />
      ),
      authFile: (
        <MiniField
          as="div"
          help={t("modelRegistry.editor.authFileHelp")}
          label={t("modelRegistry.editor.authFileLabel")}
          value={(
            <CommitTextField
              ariaLabel={t("modelRegistry.editor.authFileLabel")}
              onChange={(value) =>
                onChange(selectedModelIndex, (model) => ({ ...model, auth_file: value }))
              }
              onCommit={onCommit}
              placeholder={defaultAuthPlaceholder}
              value={selectedModel.auth_file}
            />
          )}
        />
      ),
      contextWindow: (
        <MiniField
          label={t("modelRegistry.editor.contextWindowLabel")}
          value={(
            <NumberField
              onChange={(value) => onChange(selectedModelIndex, (model) => ({ ...model, context_window: value }))}
              onCommit={onCommit}
              value={selectedModel.context_window}
            />
          )}
        />
      ),
      reasoningEffort: (
        <MiniField
          label={t("modelRegistry.editor.reasoningEffortLabel")}
          value={(
            <>
              <Select
                ariaLabel={t("modelRegistry.editor.reasoningEffortLabel")}
                disabled={selectedModelCandidate === undefined || reasoningEffortOptions.length === 0}
                // The default option keeps this list non-empty even when discovery
                // reports zero efforts, so this string never reaches the screen.
                emptyOptionsMessage={t("modelRegistry.editor.reasoningEffortDefault")}
                onChange={(next) => {
                  onChange(selectedModelIndex, (model) => ({ ...model, reasoning_effort: parseReasoningEffort(next) }));
                  onCommit?.();
                }}
                options={[
                  { label: t("modelRegistry.editor.reasoningEffortDefault"), value: "" },
                  ...reasoningEffortOptions.map((effort) => ({ label: effort, value: effort })),
                ]}
                placeholder={t("modelRegistry.editor.reasoningEffortDefault")}
                value={selectedModel.reasoning_effort ?? ""}
              />
              {reasoningEffortHint !== null ? <small className="settings-hint">{reasoningEffortHint}</small> : null}
            </>
          )}
        />
      ),
      inputTypes: (
        <MiniField
          as="div"
          help={t("modelRegistry.editor.capabilityUnspecifiedHint")}
          label={t("modelRegistry.editor.inputTypesLabel")}
          value={(
            <>
              <Row gap="tight" className="settings-model-capabilities">
                {([
                  ["supports_image_input", "modelRegistry.editor.supportsImageInputLabel"],
                  ["supports_pdf_input", "modelRegistry.editor.supportsPdfInputLabel"],
                  ["supports_audio_input", "modelRegistry.editor.supportsAudioInputLabel"],
                  ["supports_video_input", "modelRegistry.editor.supportsVideoInputLabel"],
                ] as const).map(([field, label]) => (
                  <CapabilityChip
                    key={field}
                    label={t(label)}
                    onChange={(value) => {
                      onChange(selectedModelIndex, (model) => ({ ...model, [field]: value }));
                      onCommit?.();
                    }}
                    value={selectedModel[field]}
                  />
                ))}
              </Row>
            </>
          )}
        />
      ),
      pricing: (
        <MiniField
          as="div"
          help={t("modelRegistry.editor.priceHelp")}
          label={t("modelRegistry.editor.pricingHeading")}
          value={showsApiKey ? (
            // An API-key model is costed from the bundled price table, so its
            // price is shown, not asked for.
            <>
              <Row gap="normal" className="settings-model-price-pair">
                {catalogPrice === null ? null : (
                  <>
                    <label><span>{t("modelRegistry.editor.inputPriceLabel")}</span>
                      <output className="settings-model-price-value">{formatPrice(catalogPrice.input_per_1m)}</output>
                    </label>
                    <label><span>{t("modelRegistry.editor.outputPriceLabel")}</span>
                      <output className="settings-model-price-value">{formatPrice(catalogPrice.output_per_1m)}</output>
                    </label>
                  </>
                )}
              </Row>
              {catalogPriceSettled ? (
                <small className="settings-hint">
                  {t(catalogPrice === null ? "modelRegistry.editor.priceUnknown" : "modelRegistry.editor.priceAutomatic")}
                </small>
              ) : null}
            </>
          ) : (
            <>
              <Row gap="normal" className="settings-model-price-pair">
                <label><span>{t("modelRegistry.editor.inputPriceLabel")}</span>
                  <NumberField onChange={(value) => onChange(selectedModelIndex, (model) => ({ ...model, input_price_per_1m: value }))} onCommit={onCommit} value={selectedModel.input_price_per_1m} />
                </label>
                <label><span>{t("modelRegistry.editor.outputPriceLabel")}</span>
                  <NumberField onChange={(value) => onChange(selectedModelIndex, (model) => ({ ...model, output_price_per_1m: value }))} onCommit={onCommit} value={selectedModel.output_price_per_1m} />
                </label>
              </Row>
              {catalogPriceSettled ? (
                <small className="settings-hint">
                  {t(catalogPrice === null ? "modelRegistry.editor.priceNotEstimated" : "modelRegistry.editor.priceEstimated")}
                </small>
              ) : null}
            </>
          )}
        />
      ),
      stream: (
        <MiniField
          as="div"
          label={t("modelRegistry.editor.streamResponsesLabel")}
          value={(
            <Inline as="label" className="settings-switch">
              <input
                aria-label={t("modelRegistry.editor.streamResponsesLabel")}
                checked={selectedModel.stream}
                onChange={(event) => {
                  onChange(selectedModelIndex, (model) => ({ ...model, stream: event.target.checked }));
                  onCommit?.();
                }}
                role="switch"
                type="checkbox"
              />
              <span aria-hidden="true" />
            </Inline>
          )}
        />
      ),
      requestParameters: (
        <MiniField
          as="div"
          help={t("modelRegistry.editor.argumentsHint")}
          label={t("modelRegistry.editor.argumentsHeading")}
          value={(
            <>
              <KeyValueEditor
                onChange={(value) => onChange(selectedModelIndex, (model) => ({ ...model, args: value }))}
                onCommit={onCommit}
                value={selectedModel.args}
              />
            </>
          )}
        />
      ),
    };
  }
  const fields = selectedModel === null ? null : modelFields(selectedModel);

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
                {emptyDetail ? <small>{emptyDetail}</small> : null}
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
        {adding ? addPane : selectedModel === null || fields === null ? (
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
              {fields.modelId}
              {fields.modelName}
              {showsApiKey ? (
                <>
                  {fields.apiKey}
                </>
              ) : (
                <MiniField
                  as="div"
                  label={t("modelRegistry.editor.authLabel")}
                  value={(
                    <Cluster as="p" gap="normal" className="settings-model-auth">
                      {selectedProviderDetail === null ? providerDisplayName(selectedModel.protocol) : subscriptionLabel(selectedProviderDetail)}
                      {authSignedIn ? <span className="status-ok">{t("modelRegistry.editor.signedIn")}</span> : null}
                    </Cluster>
                  )}
                />
              )}
              {fields.contextWindow}
              {fields.reasoningEffort}
            </Grid>
            <DisclosurePanel className="settings-model-advanced" summary={<span>{t("modelRegistry.editor.advancedSettings")}</span>}>
              <Grid columns="implicit" gap="tight" className="settings-model-fields">
                {fields.provider}
                {showsApiKey ? fields.apiBase : fields.authFile}
                {fields.inputTypes}
                {fields.pricing}
                {fields.stream}
                {fields.requestParameters}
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
  help,
  label,
  value,
}: {
  as?: "div" | "label";
  /** What the field is for, behind a help mark. */
  help?: string;
  label: string;
  value: ReactNode;
}) {
  return (
    <Element className="settings-mini-field">
      <span>{label}<HelpMark text={help} /></span>
      <Grid columns="implicit" gap="tight" className="settings-mini-field-control">{value}</Grid>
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
  return (
    <Grid columns="single" gap="normal" className="settings-list-editor">
      {entries.map(([key, itemValue], index) => (
        <Grid columns="implicit" gap="normal" className="settings-kv-row" key={`${index}:${key}`}>
          <CommitTextField
            onChange={(nextKey) =>
              onChange(
                Object.fromEntries(
                  entries.map((entry, itemIndex) =>
                    itemIndex === index ? [nextKey, itemValue] : entry,
                  ),
                ),
              )
            }
            onCommit={onCommit}
            value={key}
          />
          <CommitTextField
            onChange={(nextValue) =>
              onChange(
                Object.fromEntries(
                  entries.map((entry, itemIndex) =>
                    itemIndex === index ? [key, nextValue] : entry,
                  ),
                ),
              )
            }
            onCommit={onCommit}
            value={itemValue}
          />
          <Button
            onClick={() => {
              onChange(
                Object.fromEntries(entries.filter((_, itemIndex) => itemIndex !== index)),
              );
              onCommit?.();
            }}
          >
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
