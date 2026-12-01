import { Grid, Row } from "@/primitives/StyleUtilities";
import { useState, type ReactNode } from "react";
import type { ProviderDescriptor } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { HelpMark } from "@/primitives/HelpMark";
import { Select } from "@/primitives/Select";
import { ConnectFailureBlock } from "./ConnectFailureBlock";
import { connectFailureLine, type ConnectFailure, type ModelConnectFields } from "./modelConnect";
import { providerDetailForName } from "./modelRegistryMappers";
import { apiBaseExampleFor, modelIdFromModelName, providerSelectOptions, uniqueModelId } from "./subscriptionImport";

/**
 * Provider, model and key, and one connect that tests then saves. First run and
 * the Models pane ask the same question, so they share this form. Both take an
 * address, since a key for a compatible endpoint is useless without it, and a
 * login-based provider asks for its auth file instead. No provider is chosen
 * for the person: list order is not a recommendation.
 */
export function ModelConnectForm({ providers, connecting, existingModelIds = [], failure, submitClassName, secondary, onConnect }: {
  providers: readonly ProviderDescriptor[];
  /** Ids already in use, so the generated one stays unique. */
  existingModelIds?: readonly string[];
  connecting: boolean;
  failure: ConnectFailure | null;
  submitClassName?: string;
  secondary?: ReactNode;
  onConnect: (fields: ModelConnectFields) => void;
}) {
  const [provider, setProvider] = useState("");
  const [modelName, setModelName] = useState("");
  // The id follows the model name until the person writes their own.
  const [typedModelId, setTypedModelId] = useState<string | null>(null);
  const [credential, setCredential] = useState("");
  const [apiBase, setApiBase] = useState("");
  const [authFile, setAuthFile] = useState("");
  const [incomplete, setIncomplete] = useState(false);
  const detail = providerDetailForName(providers, provider);
  const needsCredential = detail?.requires_api_key ?? true;
  const offersApiBase = needsCredential && detail?.supports_custom_base_url === true;
  const apiBaseShape = apiBaseExampleFor(provider);
  function submit() {
    if (provider === "" || modelName.trim() === "" || (needsCredential && credential.trim() === "")) {
      setIncomplete(true);
      return;
    }
    setIncomplete(false);
    onConnect({ provider, modelName, modelId: modelId.trim(), credential, apiBase: offersApiBase ? apiBase : "", authFile });
  }
  const derivedModelId = modelIdFromModelName(modelName);
  const modelId = typedModelId ?? (derivedModelId === "" ? "" : uniqueModelId(derivedModelId, existingModelIds));
  const shown = incomplete ? connectFailureLine(t("modelRegistry.connect.incomplete")) : failure;
  return <Grid as="form" columns="implicit" gap="loose" className="model-connect-form" onSubmit={(event) => { event.preventDefault(); submit(); }}>
    <Grid columns="single" gap="tight" className="perdura-text-metadata model-connect-field"><span>{t("modelRegistry.editor.providerLabel")}</span>
      <Select
        ariaLabel={t("modelRegistry.editor.providerLabel")}
        matchAnchorWidth
        emptyOptionsMessage={t("modelRegistry.editor.noProvidersConfigured")}
        onChange={(next) => { setProvider(next); setIncomplete(false); }}
        options={providerSelectOptions(providers)}
        placeholder={t("modelRegistry.editor.selectProviderPlaceholder")}
        value={provider === "" ? null : provider}
      />
    </Grid>
    <Grid columns="single" gap="tight" className="perdura-text-metadata model-connect-field"><span>{t("modelRegistry.connect.modelLabel")}<HelpMark text={t("modelRegistry.connect.modelHelp")} /></span><input aria-label={t("modelRegistry.connect.modelLabel")} className="field" disabled={connecting} onChange={(event) => setModelName(event.target.value)} placeholder={t("modelRegistry.editor.modelNamePlaceholder")} value={modelName} /></Grid>
    {needsCredential ? <Grid as="label" columns="single" gap="tight" className="perdura-text-metadata model-connect-field"><span>{t("modelRegistry.editor.apiKeyLabel")}</span><input autoComplete="off" className="field" disabled={connecting} onChange={(event) => setCredential(event.target.value)} placeholder={t("modelRegistry.editor.apiKeyPaste")} type="password" value={credential} /></Grid> : null}
    {offersApiBase ? <Grid as="label" columns="single" gap="tight" className="perdura-text-metadata model-connect-field"><span>{t("modelRegistry.editor.apiBaseLabel")}</span><input className="field" disabled={connecting} onChange={(event) => setApiBase(event.target.value)} placeholder={detail?.default_api_base_url || apiBaseShape?.example || t("modelRegistry.connect.providerDefaultAddress")} value={apiBase} />{apiBaseShape === null ? null : <small className="model-connect-hint">{apiBaseShape.hint}</small>}</Grid> : null}
    {!needsCredential ? <Grid as="label" columns="single" gap="tight" className="perdura-text-metadata model-connect-field"><span>{t("modelRegistry.editor.authFileLabel")}</span><input className="field" disabled={connecting} onChange={(event) => setAuthFile(event.target.value)} placeholder={detail?.auth_file_path ?? t("modelRegistry.editor.authFilePlaceholder")} value={authFile} /></Grid> : null}
    <Grid columns="single" gap="tight" className="perdura-text-metadata model-connect-field"><span>{t("modelRegistry.editor.modelIdLabel")}<HelpMark text={t("modelRegistry.editor.modelIdHelp")} /></span><input aria-label={t("modelRegistry.editor.modelIdLabel")} className="field" disabled={connecting} onChange={(event) => setTypedModelId(event.target.value)} value={modelId} /></Grid>
    {shown === null ? null : <ConnectFailureBlock failure={shown} />}
    <Row gap="normal" className="model-connect-actions">
      {secondary}
      <Button className={submitClassName} disabled={connecting} type="submit" variant="primary">
        {connecting ? <LoadingIndicator label={t("modelRegistry.connect.connecting")} size="sm" /> : t("modelRegistry.connect.connect")}
      </Button>
    </Row>
  </Grid>;
}
