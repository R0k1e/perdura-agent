import { Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { accountUsageLabel, accountUsageWindowViews } from "@/infra/platform/accountUsagePresentation";
import { formatRelativeInstant } from "@/primitives/timeFormat";
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { DotsThree } from "@phosphor-icons/react";
import type { ApiClient } from "@/infra/platform/apiClient";
import {
  getInstanceStatusAlertThreshold,
  setInstanceStatusAlertThreshold,
  subscribeInstanceStatusAlertThreshold,
} from "@/shell/instanceStatusThreshold";
import { useNoticeStore } from "@/app/noticeStore";
import { setupProviderTestUiApiV1SetupProviderTestPost } from "@/generated/ui/client";
import {
  ModelRegistryEditor,
  ModelRegistryToolbar,
  type ModelListStatus,
  type ModelTestResult,
} from "@/domains/modelRegistry/ModelRegistryEditor";
import { ProviderTestOutcome } from "@/domains/modelRegistry/ProviderTestOutcome";
import {
  connectFailureLine,
  connectedDraft,
  providerTestFailure,
  type ConnectFailure,
  providerTestRequest,
  subscriptionDraft,
  type ModelConnectFields,
} from "@/domains/modelRegistry/modelConnect";
import { ModelConnectForm } from "@/domains/modelRegistry/ModelConnectForm";
import {
  defaultApiBaseForProvider,
  draftsFromUnknownModelSettingsValue,
  modelSettingsPatchFromDrafts,
  providerDetailForName,
} from "@/domains/modelRegistry/modelRegistryMappers";
import { displayModelLabel, type ModelRegistryDraft } from "@/domains/modelRegistry/modelRegistryDraft";
import { LocalSubscriptionList } from "@/domains/modelRegistry/SubscriptionImportRow";
import {
  localSubscriptionProviders,
  providerDisplayName,
  providersWithOwnAuthFile,
  subscriptionLabel,
  uniqueModelId,
  useSubscriptionProbes,
} from "@/domains/modelRegistry/subscriptionImport";
import type {
  ScopedSettingsPatch,
} from "@/generated/ui/schemas";
import type {
  LocalizedSettingsDocument,
  LocalizedSettingsField,
  LocalizedSettingsGroup,
} from "./settingsPresentation";
import type { ScopedSettingsTarget } from "@/domains/settings/scopedSettingsTarget";
import type {
  DashboardRuntimeAccountUsageView,
} from "@/generated/ui/schemas";
import type { ProviderDescriptor } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { failureStatement, FailureNote } from "@/infra/platform/failurePresentation";
import {
  createMutationIntent,
  mutationRequestOptions,
} from "@/infra/platform/mutationIntent";
import { Button } from "@/primitives/Button";
import { ConfirmDialog } from "@/primitives/dialog/ConfirmDialog";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";
import {
  SettingField,
  SettingsGroup,
  SettingsSectionFrame,
} from "@/primitives/settingsDisplay";
import { presentScopedValue } from "@/primitives/scopedValuePresentation";
import {
  availableModelIds,
  fieldEditableAtTarget,
  findScopedField,
  inheritedValueOptionLabel,
  isRecord,
  type ModelsFieldMetadataView,
} from "./scopedFieldMetadata";
import { useAutoSave } from "./useAutoSave";
import { SettingsDraftRecovery, useImmediateSettingsSave, useSettingsDraftRecovery } from "./SettingsDraftRecovery";
import { settingsFieldAnchorId } from "./settingsSearch";
import { CapacityMeter } from "@/primitives/CapacityMeter";
import { settingsGroupAnchorId } from "./settingsSearch";
import { hint, whenTruncated } from "@/primitives/tooltip";

type EditableModelDraft = ModelRegistryDraft;

type AccountUsageDetailView = {
  label: string;
  value: string;
};

export function ModelsSection({
  api,
  onSaveScopedSettings,
  onRefreshScopedSettings,
  readOnly,
  showBackendBlocks,
  accountUsage,
  scopedSettingsDocument,
  scopedSettingsTarget,
  groups,
}: {
  api: ApiClient;
  onSaveScopedSettings: (patch: ScopedSettingsPatch) => Promise<void>;
  onRefreshScopedSettings: () => Promise<void>;
  readOnly: boolean;
  showBackendBlocks: boolean;
  accountUsage: DashboardRuntimeAccountUsageView | null;
  scopedSettingsDocument: LocalizedSettingsDocument | null;
  scopedSettingsTarget: ScopedSettingsTarget;
  groups: readonly LocalizedSettingsGroup[];
}) {
  const { pushFailureNotice } = useNoticeStore();
  const [testResults, setTestResults] = useState<Map<string, ModelTestResult>>(new Map());
  const [testingModelId, setTestingModelId] = useState<string | null>(null);

  async function handleTest(model: EditableModelDraft) {
    if (testingModelId !== null) {
      return;
    }
    setTestingModelId(model.id);
    const signature = modelTestSignature(model, providerDetails);
    try {
      const intent = createMutationIntent({ modelId: model.id });
      const result = await setupProviderTestUiApiV1SetupProviderTestPost(
        {
          model_entry: providerTestRequest(model, providerDetails).model_entry,
          auth_mode: model.auth_mode,
        },
        mutationRequestOptions(intent),
        api.fetch,
      );
      setTestResults((prev) =>
        new Map(prev).set(model.id, {
          kind: "answered",
          response: result,
          signature,
        }),
      );
    } catch (error) {
      setTestResults((prev) => new Map(prev).set(model.id, { kind: "failed", failure: error, signature }));
    } finally {
      setTestingModelId(null);
    }
  }
  const scopedRegistryField =
    scopedSettingsDocument === null
      ? null
      : findScopedField(scopedSettingsDocument, "models.models");
  const scopedDefaultModelValueField =
    scopedSettingsDocument === null
      ? null
      : findScopedField(scopedSettingsDocument, "models.default_model_id");
  const providerDetails = modelProviderDetails(scopedRegistryField);
  const effectiveDefaultModelId =
    typeof scopedDefaultModelValueField?.effective_value === "string"
      ? scopedDefaultModelValueField.effective_value
      : "";
  const registrySourceModels =
    scopedRegistryField !== null
      ? editableModelDraftsFromScopedValue(scopedRegistryField.effective_value)
      : [];
  const {
    probes: subscriptionProbes,
    recheck: recheckSubscriptions,
    refreshing: refreshingSubscriptions,
    refreshFailure: subscriptionRefreshFailure,
  } =
    useSubscriptionProbes(api, providerDetails, onRefreshScopedSettings);
  const [{ defaultModelId, modelsDraft }, setRegistryDraft] = useState({ defaultModelId: effectiveDefaultModelId, modelsDraft: registrySourceModels });
  const setDefaultModelId = (value: string) => setRegistryDraft(current => ({ ...current, defaultModelId: value }));
  const setModelsDraft = (value: EditableModelDraft[] | ((current: EditableModelDraft[]) => EditableModelDraft[])) => setRegistryDraft(current => ({ ...current, modelsDraft: typeof value === "function" ? value(current.modelsDraft) : value }));
  const latestCanonical = useRef({ document: scopedSettingsDocument, defaultModelId: effectiveDefaultModelId, models: registrySourceModels });
  latestCanonical.current = { document: scopedSettingsDocument, defaultModelId: effectiveDefaultModelId, models: registrySourceModels };
  const recovery = useSettingsDraftRecovery();
  const scopedModelSave = useImmediateSettingsSave(onSaveScopedSettings);
  const [saveFailure, setSaveFailure] = useState<unknown>(null);
  const saveIntent = useRef(onSaveScopedSettings);
  const modelEdits = useRef({ version: 0, saved: 0 });
  const markModelEdit = () => {
    if (modelEdits.current.version === modelEdits.current.saved) saveIntent.current = onSaveScopedSettings;
    modelEdits.current.version += 1;
  };
  // The reader's place is a model's identity, and every position is derived from
  // it at render. A refetch can replace, reorder or extend the list without any
  // effect writing the selection, so nothing can snap it back to the default.
  const [selectedModelId, setSelectedModelId] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [connectFailure, setConnectFailure] = useState<ConnectFailure | null>(null);
  const [localError, setLocalError] = useState("");
  const registryEditable =
    !readOnly && fieldEditableAtTarget(scopedRegistryField, scopedSettingsTarget);
  const defaultModelGroup = groups.find((group) => group.kind === "default-model");
  const modelRegistryGroup = groups.find((group) => group.kind === "model-registry");

  const [modelsCommitSignal, setModelsCommitSignal] = useState(0);
  const bumpModelsCommit = useCallback(() => setModelsCommitSignal((n) => n + 1), []);

  useEffect(() => {
    if (modelEdits.current.version !== modelEdits.current.saved) return;
    const nextModels =
      scopedRegistryField !== null
        ? editableModelDraftsFromScopedValue(scopedRegistryField.effective_value)
        : [];
    setDefaultModelId(effectiveDefaultModelId);
    setModelsDraft(nextModels);
  }, [effectiveDefaultModelId, scopedRegistryField?.effective_value]);

  const selectedModelIndex = selectedIndexIn(modelsDraft, selectedModelId, defaultModelId);

  const duplicateModelIds = useMemo(() => {
    const counts = new Map<string, number>();
    for (const model of modelsDraft) {
      const id = model.model_id.trim();
      if (id) {
        counts.set(id, (counts.get(id) ?? 0) + 1);
      }
    }
    return new Set([...counts].filter(([, count]) => count > 1).map(([id]) => id));
  }, [modelsDraft]);

  const modelsDirty =
    registryEditable &&
    modelEdits.current.version !== modelEdits.current.saved;

  const registryDirty =
    registryEditable && modelsDirty && duplicateModelIds.size === 0;
  const saveModelsRegistry = async (save = saveIntent.current) => {
    const validationMessage = validateRegistryForSave(defaultModelId, modelsDraft);
    if (validationMessage !== null) {
      setLocalError(validationMessage);
      return;
    }
    setLocalError("");
    const dispatchedVersion = modelEdits.current.version;
    const dispatchedDocument = scopedSettingsDocument;
    try {
      await save({ models: modelSettingsPatchFromDrafts(defaultModelId, modelsDraft, providerDetails) });
      modelEdits.current.saved = dispatchedVersion;
      if (modelEdits.current.version === dispatchedVersion && latestCanonical.current.document !== dispatchedDocument) {
        setDefaultModelId(latestCanonical.current.defaultModelId);
        setModelsDraft(latestCanonical.current.models);
      } else {
        setModelsDraft((current) => [...current]);
      }
      setSaveFailure(null);
    } catch (error) {
      setSaveFailure(error);
      pushFailureNotice(t("settings.modelsSection.saveRegistryFailed"), error);
    }
  };
  useAutoSave(modelsCommitSignal, registryDirty && saveFailure === null, () => { void saveModelsRegistry(); });

  const providerOptions = uniqueSorted([
    ...providerDetails.map((detail) => detail.name),
    ...modelsDraft.map((model) => model.protocol),
  ]);
  const duplicateRegistryIds = new Set(
    [...new Set(modelsDraft.map((model) => model.model_id.trim()).filter((id) => id.length > 0))]
      .filter((id) => modelsDraft.filter((model) => model.model_id.trim() === id).length > 1),
  );
  function updateModel(
    index: number,
    updater: (model: EditableModelDraft) => EditableModelDraft,
  ) {
    markModelEdit();
    setRegistryDraft(current => {
      const currentModel = current.modelsDraft[index];
      if (currentModel === undefined) return current;
      const nextModel = updater(currentModel);
      if (nextModel.model_id !== currentModel.model_id && index === selectedModelIndex) setSelectedModelId(nextModel.model_id);
      return {
        defaultModelId: current.defaultModelId === currentModel.model_id ? nextModel.model_id : current.defaultModelId,
        modelsDraft: current.modelsDraft.map((model, itemIndex) => itemIndex === index ? nextModel : model),
      };
    });
  }

  /** Adds one model to the registry, makes it the reader's place and saves. */
  function addDraft(draft: EditableModelDraft) {
    markModelEdit();
    setModelsDraft((current) => [...current, draft]);
    if (!defaultModelId) setDefaultModelId(draft.model_id);
    setSelectedModelId(draft.model_id);
    setAdding(false);
    setConnectFailure(null);
    setLocalError("");
    bumpModelsCommit();
  }

  // Tested before it is saved, so a refused key never reaches the registry.
  async function connectModel(fields: ModelConnectFields) {
    setConnecting(true);
    setConnectFailure(null);
    const draft = connectedDraft({ idPrefix: "settings-model", fields, existing: modelsDraft, providerDetails });
    try {
      const response = await setupProviderTestUiApiV1SetupProviderTestPost(
        providerTestRequest(draft, providerDetails),
        mutationRequestOptions(createMutationIntent({ modelId: draft.model_id })),
        api.fetch,
      );
      if (response.ok) addDraft(draft);
      else setConnectFailure(providerTestFailure(response));
    } catch (error) {
      setConnectFailure(connectFailureLine(failureStatement(error)));
    } finally {
      setConnecting(false);
    }
  }

  function duplicateModel(model: EditableModelDraft) {
    const modelId = uniqueModelId(`${model.model_id}-copy`, modelsDraft.map((candidate) => candidate.model_id));
    addDraft({ ...model, id: `settings-model:copy:${modelId}`, model_id: modelId });
  }

  // The same offer first-run setup makes, in the other place an operator adds a
  // model. A subscription already logged in on this host becomes a registry
  // entry with its discovered model, and the first entry a registry gets also
  // becomes its default, since an entry nothing selects would run nothing.
  function importSubscription(providerName: string) {
    const probe = subscriptionProbes[providerName] ?? null;
    const provider = providerDetailForName(providerDetails, providerName);
    // The entry opens in the editor, whose model picker lists the rest; the
    // provider's first listed model is only where that entry starts.
    const modelName = probe?.models[0] ?? null;
    if (probe?.status !== "available" || modelName === null || provider === null) {
      setLocalError(
        probe?.message
        ?? t("modelRegistry.subscriptionImport.notAvailable", { provider: providerName }),
      );
      return;
    }
    addDraft(subscriptionDraft({ idPrefix: "settings-model", modelName, provider, existing: modelsDraft, providerDetails }));
  }

  // The single removal authority. The default model never reaches it: its menu
  // item is disabled, so a live reference cannot be deleted from under itself.
  function removeModel(removed: EditableModelDraft) {
    markModelEdit();
    const nextModels = modelsDraft.filter((model) => model.id !== removed.id);
    setModelsDraft(nextModels);
    setSelectedModelId(nextModels[Math.min(selectedModelIndex, nextModels.length - 1)]?.model_id ?? null);
    setLocalError("");
    bumpModelsCommit();
  }
  const defaultModelEffectiveValue =
    typeof scopedDefaultModelValueField?.effective_value === "string"
      ? scopedDefaultModelValueField.effective_value
      : null;
  const defaultModelLocalValue =
    typeof scopedDefaultModelValueField?.local_value === "string"
      ? scopedDefaultModelValueField.local_value
      : null;
  // Instance editing keeps the picker in sync with the live registry draft; owner
  // scopes read the registered ids from the field metadata instead of holding a
  // registry of their own.
  const registryModelIds = registryEditable
    ? modelsDraft.map((model) => model.model_id)
    : availableModelIds(scopedDefaultModelValueField);
  const defaultModelOptions = [
    ...new Set(
      [
        ...registryModelIds,
        defaultModelEffectiveValue ?? "",
        defaultModelLocalValue ?? "",
      ]
        .map((value) => value.trim())
        .filter((value) => value.length > 0),
    ),
  ].sort((left, right) => left.localeCompare(right));
  const defaultModelSelectValue = registryEditable
    ? defaultModelId
    : (defaultModelLocalValue ?? "");

  function modelStatus(model: EditableModelDraft): ModelListStatus {
    const provider = providerDetails.find((detail) => detail.name === model.protocol);
    return provider?.requires_api_key === true && model.api_key_ref === "" && model.api_key === "" ? "attention" : "ready";
  }

  function changeDefaultModel(nextValue: string) {
    if (registryEditable) {
      markModelEdit();
      setDefaultModelId(nextValue);
      bumpModelsCommit();
      return;
    }
    scopedModelSave.save({
      models: {
        default_model_id: nextValue.length === 0 ? null : nextValue,
      },
    });
  }

  const selectedModel = modelsDraft[selectedModelIndex] ?? null;
  // A scope without a registry of its own chooses among the Instance's models;
  // the registry itself states its default on the model in its detail pane.
  const defaultModelToolbar =
    scopedDefaultModelValueField === null ? null : readOnly ? (
      // Summary, not a disabled picker: the value that actually applies, as text.
      <div id={settingsFieldAnchorId("models.default_model_id")} tabIndex={-1}>
        <SettingField label={scopedDefaultModelValueField.title}>
          <span className="field field--readonly">
            {presentScopedValue({
              effectiveValue: scopedDefaultModelValueField.effective_value,
              inheritedFrom: scopedDefaultModelValueField.inherited_from,
              localValue: scopedDefaultModelValueField.local_value,
            }).text}
          </span>
        </SettingField>
      </div>
    ) : (
      <div id={settingsFieldAnchorId("models.default_model_id")} tabIndex={-1}>
        <ModelRegistryToolbar
          defaultModelDetail={undefined}
          defaultModelLabel={scopedDefaultModelValueField.title}
          defaultModelOptions={[
            { label: inheritedValueOptionLabel(scopedDefaultModelValueField), value: "" },
            ...defaultModelOptions.map((option) => ({ label: option, value: option })),
          ]}
          defaultModelValue={defaultModelSelectValue}
          onDefaultModelChange={changeDefaultModel}
        />
      </div>
    );

  if (defaultModelGroup === undefined) {
    throw new Error("ModelsSection requires a default-model group");
  }

  return (
    <SettingsSectionFrame>
      <SettingsDraftRecovery failure={saveFailure} onRetry={() => saveModelsRegistry(recovery?.retry ?? onSaveScopedSettings)} onReload={async () => {
        try {
          const reloaded = recovery === null ? scopedSettingsDocument : await recovery.reload();
          const defaultValue = reloaded?.fields.find((field) => field.key === "models.default_model_id")?.effective_value;
          const registryValue = reloaded?.fields.find((field) => field.key === "models.models")?.effective_value;
          modelEdits.current.saved = modelEdits.current.version;
          setDefaultModelId(typeof defaultValue === "string" ? defaultValue : "");
          setModelsDraft(editableModelDraftsFromScopedValue(registryValue));
          setSaveFailure(null);
        } catch (failure) { setSaveFailure(failure); }
      }} />
      {scopedModelSave.note}
      {localError ? (
        <p className="status-error">{localError}</p>
      ) : duplicateModelIds.size > 0 ? (
        <p className="status-error">{t("settings.modelsSection.duplicateModelIds")}</p>
      ) : null}
      {scopedSettingsDocument === null ? (
        <p className="status-note">{t("settings.modelsSection.scopedUnavailable")}</p>
      ) : scopedDefaultModelValueField === null ? (
        <p className="status-note">{t("settings.modelsSection.defaultsUnavailable")}</p>
      ) : null}
      {showBackendBlocks ? <AccountUsageStrip providerDetails={providerDetails} usage={accountUsage} /> : null}
      {modelRegistryGroup === undefined || !registryEditable ? (
        <SettingsGroup
          anchorId={settingsGroupAnchorId(defaultModelGroup.id)}
          title={defaultModelGroup.title}
        >
          {defaultModelToolbar ?? (
            <p className="status-note">{t("settings.modelsSection.defaultsUnavailable")}</p>
          )}
        </SettingsGroup>
      ) : null}
      {modelRegistryGroup !== undefined ? (
        <Grid columns="implicit"
          className="settings-model-registry-surface"
          id={settingsFieldAnchorId("models.models")}
          tabIndex={-1}
        >
          <span id={settingsGroupAnchorId(modelRegistryGroup.id)} tabIndex={-1} />
          {registryEditable ? <>
            <span id={settingsGroupAnchorId(defaultModelGroup.id)} tabIndex={-1} />
            <span id={settingsFieldAnchorId("models.default_model_id")} tabIndex={-1} />
          </> : null}
          {scopedRegistryField !== null ? (
            <ModelRegistryEditor
              adding={adding || modelsDraft.length === 0}
              addPane={registryEditable ? (
                <Grid columns="single" gap="normal" className="settings-model-add-pane">
                  <Row as="header" align="center" gap="normal" className="settings-model-detail-head">
                    <Grid columns="single" gap="tight" className="settings-model-detail-title"><h3 tabIndex={-1}>{t("modelRegistry.editor.addModel")}</h3><small>{t("settings.modelsSection.addLead")}</small></Grid>
                  </Row>
                  <ModelConnectForm
                    connecting={connecting}
                    existingModelIds={modelsDraft.map((model) => model.model_id)}
                    failure={connectFailure}
                    key={providerDetails.map((detail) => detail.name).join("\n")}
                    onConnect={(fields) => { void connectModel(fields); }}
                    providers={providerDetails}
                    secondary={modelsDraft.length === 0 ? undefined : <Button disabled={connecting} onClick={() => { setAdding(false); setConnectFailure(null); }} variant="secondary">{t("personal.cancelEdit")}</Button>}
                  />
                </Grid>
              ) : undefined}
              api={api}
              authSignedIn={selectedModel !== null && (subscriptionProbes[selectedModel.protocol]?.status === "available" || providerDetailForName(providerDetails, selectedModel.protocol)?.login_status === "logged_in")}
              defaultModelId={defaultModelId}
              detailContent={(() => {
                const testResult = selectedModel === null ? undefined : testResults.get(selectedModel.id);
                if (testResult === undefined || selectedModel === null
                  || testResult.signature !== modelTestSignature(selectedModel, providerDetails)) {
                  return null;
                }
                return testResult.kind === "failed"
                  ? <FailureNote className="settings-model-detail-notice" failure={testResult.failure} />
                  : <ProviderTestOutcome response={testResult.response} />;
              })()}
              detailToolbar={selectedModel === null ? null : (
                <ModelDetailHead
                  editable={registryEditable}
                  isDefault={selectedModel.model_id === defaultModelId}
                  model={selectedModel}
                  onDelete={() => removeModel(selectedModel)}
                  onDuplicate={() => duplicateModel(selectedModel)}
                  onSetDefault={() => changeDefaultModel(selectedModel.model_id)}
                  onTest={() => { void handleTest(selectedModel); }}
                  source={modelSourceLine(selectedModel, providerDetails)}
                  testing={testingModelId === selectedModel.id}
                  title={displayModelLabel(selectedModel, duplicateRegistryIds)}
                />
              )}
              duplicateNames={duplicateRegistryIds}
              emptyDetail=""
              emptyTitle={t("settings.modelsSection.noRegisteredModelsTitle")}
              listFooter={registryEditable ? (
                <LocalSubscriptionList
                  catalogPending={false}
                  connectedProviders={new Set(modelsDraft.map((model) => model.protocol))}
                  importingProvider={null}
                  onImport={importSubscription}
                  onRecheck={recheckSubscriptions}
                  probes={subscriptionProbes}
                  providerDetails={providerDetails}
                  providersWithOwnAuthFile={providersWithOwnAuthFile(modelsDraft)}
                  refreshFailure={subscriptionRefreshFailure}
                  refreshing={refreshingSubscriptions}
                />
              ) : null}
              modelStatus={modelStatus}
              models={modelsDraft}
              onAdd={() => setAdding(true)}
              onChange={updateModel}
              onCommit={bumpModelsCommit}
              onProviderChange={(model, nextProvider, nextProviderDetail) => {
                const currentProviderDetail = providerDetailForName(
                  providerDetails,
                  model.protocol,
                );
                const currentApiBase = model.api_base.trim();
                const currentProviderDefault = defaultApiBaseForProvider(currentProviderDetail);
                const nextProviderDefault = defaultApiBaseForProvider(nextProviderDetail);
                const nextApiBase =
                  currentApiBase.length === 0 || currentApiBase === currentProviderDefault
                    ? nextProviderDefault
                    : model.api_base;
                return {
                  ...model,
                  protocol: nextProvider,
                  auth_mode: nextProviderDetail?.auth_mode ?? null,
                  api_base: nextApiBase,
                };
              }}
              onSelect={(index) => {
                setSelectedModelId(modelsDraft[index]?.model_id ?? null);
                setAdding(false);
              }}
              providerDetails={providerDetails}
              providerOptions={providerOptions}
              renderListMeta={(model) => modelSourceLine(model, providerDetails, true)}
              selectedModelIndex={selectedModelIndex}
            />
          ) : (
            <p className="status-note">
              {t("settings.modelsSection.registryUnavailable")}
            </p>
          )}
        </Grid>
      ) : null}
    </SettingsSectionFrame>
  );
}

function modelTestSignature(
  model: EditableModelDraft,
  providerDetails: readonly ProviderDescriptor[],
): string {
  return JSON.stringify({
    model_entry: providerTestRequest(model, providerDetails).model_entry,
    auth_mode: model.auth_mode,
  });
}

/** The selected model's position, or the default's when its identity is gone. */
export function selectedIndexIn(
  models: readonly Pick<ModelRegistryDraft, "model_id">[],
  selectedModelId: string | null,
  defaultModelId: string,
): number {
  const selected = selectedModelId === null ? -1 : models.findIndex((model) => model.model_id === selectedModelId);
  return selected >= 0 ? selected : Math.max(models.findIndex((model) => model.model_id === defaultModelId), 0);
}

/** How a model reaches its provider, in the words of the list and the detail head. */
function modelSourceLine(
  model: EditableModelDraft,
  providerDetails: readonly ProviderDescriptor[],
  brief = false,
): string {
  const provider = providerDetails.find((detail) => detail.name === model.protocol);
  const subscription = provider !== undefined && localSubscriptionProviders([provider]).length === 1;
  const source = subscription ? subscriptionLabel(provider) : t("settings.modelsSection.credentialSource");
  return subscription || brief || model.protocol === "" ? source : `${source} · ${providerDisplayName(model.protocol)}`;
}

function ModelDetailHead({ editable, isDefault, model, onDelete, onDuplicate, onSetDefault, onTest, source, testing, title }: {
  editable: boolean;
  isDefault: boolean;
  model: EditableModelDraft;
  onDelete: () => void;
  onDuplicate: () => void;
  onSetDefault: () => void;
  onTest: () => void;
  source: string;
  testing: boolean;
  title: string;
}) {
  const anchor = useRef<HTMLDivElement>(null);
  const [menuOpen, setMenuOpen] = useState(false);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  return <>
    <Grid columns="single" gap="tight" className="settings-model-detail-title"><h3 tabIndex={-1} {...whenTruncated()}>{title}</h3><small>{source}</small></Grid>
    {editable ? <Row align="center" gap="tight" className="settings-model-detail-actions" ref={anchor}>
      {isDefault ? null : <Button onClick={onSetDefault} variant="secondary">{t("settings.modelsSection.setDefault")}</Button>}
      <Button disabled={testing} onClick={onTest} variant="secondary">{testing ? t("modelRegistry.editor.testing") : t("settings.modelsSection.testModel")}</Button>
      <Button aria-expanded={menuOpen} aria-haspopup="menu" aria-label={t("settings.modelsSection.moreActions")} onClick={() => setMenuOpen((open) => !open)} variant="icon"><DotsThree aria-hidden="true" size={18} /></Button>
      <AnchoredPopover anchorRef={anchor} aria-label={t("settings.modelsSection.moreActions")} className="workspace-directory-menu" matchAnchorWidth={false} onDismiss={() => setMenuOpen(false)} open={menuOpen} placement="bottom-end" role="menu">
        <Button onClick={() => { setMenuOpen(false); onDuplicate(); }} role="menuitem" variant="row">{t("settings.modelsSection.duplicateModel")}</Button>
        <Button disabled={isDefault} onClick={() => { setMenuOpen(false); setConfirmingDelete(true); }} role="menuitem" {...hint(isDefault ? t("settings.modelsSection.referencedByDefaultModel") : undefined)} variant="row">{t("settings.modelsSection.deleteModel")}</Button>
      </AnchoredPopover>
    </Row> : null}
    <ConfirmDialog
      confirmLabel={t("modelRegistry.editor.deleteSelectedConfirmButton")}
      detail={t("modelRegistry.editor.deleteSelectedConfirmDetail", { models: model.model_id })}
      onCancel={() => setConfirmingDelete(false)}
      onConfirm={() => { setConfirmingDelete(false); onDelete(); }}
      open={confirmingDelete}
      title={t("modelRegistry.editor.deleteSelectedConfirmTitle")}
    />
  </>;
}

/**
 * The account a subscription runs on, as one grid whose columns line up: the
 * plan, each window's meter and share on one row; where the usage comes from,
 * when the window resets and when to warn on the row below. The threshold is
 * read as a sentence and edited only on request.
 */
function AccountUsageStrip({ providerDetails, usage }: { providerDetails: readonly ProviderDescriptor[]; usage: DashboardRuntimeAccountUsageView | null }) {
  const alertThreshold = useSyncExternalStore(subscribeInstanceStatusAlertThreshold, getInstanceStatusAlertThreshold, getInstanceStatusAlertThreshold);
  if (usage === null || !usage.supported) {
    return <Grid columns="implicit" gap="tight-loose" className="settings-usage-strip is-unsupported">
      <p className="status-note">{t(usage === null ? "settings.modelsSection.accountUsage.unavailableForBackend" : "settings.modelsSection.accountUsage.notSupported")}</p>
      <AlertThreshold />
    </Grid>;
  }
  const windows = accountUsageWindowViews(usage, alertThreshold);
  const details = accountUsageDetailViews(usage);
  const providerName = usage.provider ?? t("settings.modelsSection.accountUsage.unknownProvider");
  const provider = usage.provider == null ? null : providerDetailForName(providerDetails, usage.provider);
  const source = provider !== null && localSubscriptionProviders([provider]).length === 1 ? subscriptionLabel(provider) : providerName;
  const plan = usage.plan || providerName;
  const sourceLine = `${source}${usage.access_ready ? "" : ` · ${t("settings.modelsSection.accountUsage.needsSetup")}`}`;
  const failureNote = accountUsageFailureNote(usage, windows.length > 0);
  return <Grid columns="implicit" gap="tight-loose" className="settings-usage-strip">
    {windows.length === 0 ? <>
      <strong className="settings-usage-plan">{plan}</strong>
      {failureNote === null ? <p className="status-note settings-usage-span">{t("settings.modelsSection.accountUsage.noWindows")}</p> : <span />}
      <Text role="metadata" className="settings-usage-source">{sourceLine}</Text>
      <span />
      <AlertThreshold />
    </> : windows.map((window, index) => <Fragment key={window.label}>
      {index === 0 ? <strong className="settings-usage-plan">{plan}</strong> : <span />}
      {/* Unknown usage draws an empty rail; the label says so, and does not claim a remaining percent. */}
      <CapacityMeter fraction={window.remainingPercent === null ? null : window.remainingPercent / 100} tone={window.tone} />
      <span className="settings-usage-percent">{window.remainingPercent === null
        ? t("settings.modelsSection.accountUsage.windowShare", { label: window.label, percent: "--" })
        : t("settings.modelsSection.accountUsage.windowRemaining", { label: window.label, percent: String(window.remainingPercent) })}</span>
      {index === 0 ? <Text role="metadata" className="settings-usage-source">{sourceLine}</Text> : <span />}
      <Text role="metadata" className="settings-usage-reset">{window.resetDetail ?? (window.remainingPercent === null ? t("settings.modelsSection.accountUsage.unavailable") : "")}</Text>
      {index === 0 ? <AlertThreshold /> : <span />}
    </Fragment>)}
    {failureNote === null ? null : <p className={usage.access_ready && usage.error_code == null ? "status-error settings-usage-wide" : "status-note settings-usage-wide"}>{failureNote}</p>}
    {details.length > 0 ? <Text as="div" role="metadata" className="settings-usage-ledger settings-usage-wide">
      {details.map((detail) => <span key={`${detail.label}:${detail.value}`}>{detail.label}: <code>{detail.value}</code></span>)}
    </Text> : null}
  </Grid>;
}

/**
 * One sentence for a failed usage read. A coded failure is said in the Dashboard's own
 * words, with the age of the last good read when its windows are still shown; an
 * uncoded error is a configuration message the Host wrote for the person.
 */
function accountUsageFailureNote(usage: DashboardRuntimeAccountUsageView, showingLastGood: boolean): string | null {
  if (!usage.error) return null;
  if (usage.error_code == null) return usage.error;
  const reason = t(usage.error_code === "rate_limited" ? "settings.modelsSection.accountUsage.rateLimited" : "settings.modelsSection.accountUsage.temporarilyUnavailable");
  return showingLastGood && usage.fetched_at != null
    ? `${reason} ${t("settings.modelsSection.accountUsage.lastReadAge", { age: formatRelativeInstant(usage.fetched_at) })}`
    : reason;
}

/** "Alert at 80% · edit": the threshold as a sentence, an input only once edit is pressed. */
function AlertThreshold() {
  const alertThreshold = useSyncExternalStore(subscribeInstanceStatusAlertThreshold, getInstanceStatusAlertThreshold, getInstanceStatusAlertThreshold);
  const [editing, setEditing] = useState(false);
  if (!editing) {
    return <Inline as="span" gap="tight" className="perdura-text-metadata settings-usage-threshold" {...hint(t("settings.modelsSection.alertThresholdHelp"))}>
      {t("settings.modelsSection.alertAt", { percent: String(alertThreshold) })}
      {" · "}
      <Button onClick={() => setEditing(true)} size="sm" variant="link">{t("settings.modelsSection.editThreshold")}</Button>
    </Inline>;
  }
  return <Inline as="label" gap="tight" className="perdura-text-metadata settings-usage-threshold">
    <span>{t("settings.modelsSection.alertThresholdBefore")}</span>
    <input
      aria-label={t("settings.modelsSection.alertThresholdInputAriaLabel")}
      autoFocus
      className="field"
      id="settings-models-alert-threshold"
      max={100}
      min={1}
      onBlur={() => setEditing(false)}
      onChange={(event) => {
        const parsed = Number(event.target.value);
        if (Number.isFinite(parsed)) setInstanceStatusAlertThreshold(parsed);
      }}
      onKeyDown={(event) => { if (event.key === "Enter" || event.key === "Escape") setEditing(false); }}
      {...hint(t("settings.modelsSection.alertThresholdHelp"))}
      type="number"
      value={alertThreshold}
    />
    <span>{t("settings.modelsSection.alertThresholdAfter")}</span>
  </Inline>;
}

/**
 * Prose lines that are not one of the structured windows above -- provider
 * details like "Credits balance: $12.50" and the header lines
 * `render_account_usage_lines` always emits. A line is recognised as "the
 * window already shown structurally" by an exact label prefix against the
 * real `windows` labels, never by parsing a percentage back out of it.
 */
function accountUsageDetailViews(usage: DashboardRuntimeAccountUsageView): AccountUsageDetailView[] {
  const windowLabels = (usage.windows ?? []).map((window) => window.label);
  const details: AccountUsageDetailView[] = [];
  for (const line of usage.lines ?? []) {
    const trimmedLine = line.trim();
    if (!trimmedLine || trimmedLine.startsWith("📈 ") || trimmedLine.startsWith("Provider: ")) {
      continue;
    }
    if (windowLabels.some((label) => trimmedLine.startsWith(`${label}:`))) {
      continue;
    }
    details.push(parseAccountUsageDetail(trimmedLine));
  }
  return details;
}

function parseAccountUsageDetail(line: string): AccountUsageDetailView {
  const detailMatch = /^(?<label>[^:]+): (?<value>.+)$/u.exec(line);
  if (!detailMatch?.groups) {
    return { label: t("settings.modelsSection.accountUsage.detailFallbackLabel"), value: line };
  }
  return {
    label: accountUsageLabel(detailMatch.groups.label.trim()),
    value: detailMatch.groups.value.trim() === "unlimited" ? t("settings.modelsSection.accountUsage.unlimited") : detailMatch.groups.value.trim(),
  };
}

function modelProviderDetails(field: LocalizedSettingsField | null): ProviderDescriptor[] {
  if (!isModelsFieldMetadata(field?.metadata)) {
    return [];
  }
  return field.metadata.protocol_details;
}

function isModelsFieldMetadata(value: unknown): value is ModelsFieldMetadataView {
  if (!isRecord(value)) {
    return false;
  }
  if (!Array.isArray(value.protocol_details)) {
    return false;
  }
  return value.protocol_details.every(isProviderDescriptor);
}

function isProviderDescriptor(value: unknown): value is ProviderDescriptor {
  if (!isRecord(value)) {
    return false;
  }
  return (
    typeof value.name === "string"
    && typeof value.auth_mode === "string"
    && (typeof value.default_api_base_url === "string" || value.default_api_base_url === null)
    && typeof value.auth_label === "string"
    && typeof value.auth_copy === "string"
    && typeof value.requires_api_key === "boolean"
    && typeof value.accepts_auth_file === "boolean"
    && typeof value.account_usage_access_mode === "string"
    && (value.supports_custom_base_url === undefined || typeof value.supports_custom_base_url === "boolean")
    && (typeof value.auth_file_path === "string" || value.auth_file_path === null)
    && typeof value.login_status === "string"
  );
}

function uniqueSorted(items: string[]): string[] {
  return [...new Set(items.filter(Boolean))].sort((left, right) => left.localeCompare(right));
}

function editableModelDraftsFromScopedValue(value: unknown): EditableModelDraft[] {
  return draftsFromUnknownModelSettingsValue(value, "settings-model");
}

function validateRegistryForSave(
  defaultModelId: string,
  models: readonly EditableModelDraft[],
): string | null {
  if (models.length === 0) {
    return t("settings.modelsSection.validation.addAtLeastOneModel");
  }
  const normalizedDefault = defaultModelId.trim();
  if (normalizedDefault.length === 0) {
    return t("settings.modelsSection.validation.selectDefaultModel");
  }
  const modelIds = models.map((model) => model.model_id.trim());
  if (modelIds.some((modelId) => modelId.length === 0)) {
    return t("settings.modelsSection.validation.everyModelNeedsId");
  }
  const modelNames = models.map((model) => model.model_name.trim());
  if (modelNames.some((modelName) => modelName.length === 0)) {
    return t("settings.modelsSection.validation.everyModelNeedsName");
  }
  const providers = models.map((model) => model.protocol.trim());
  if (providers.some((provider) => provider.length === 0)) {
    return t("settings.modelsSection.validation.everyModelNeedsProvider");
  }
  if (new Set(modelIds).size !== modelIds.length) {
    return t("settings.modelsSection.duplicateModelIds");
  }
  if (!modelIds.includes(normalizedDefault)) {
    return t("settings.modelsSection.validation.defaultModelMustReferenceConfigured");
  }
  return null;
}
